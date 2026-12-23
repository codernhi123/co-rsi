"""Freeze anonymous model judgments before native HumanEval+ verification.

Run from the repository with model credentials in the environment. No hidden tests
or canonical solution are sent to the generator or judge. Outputs are append-free;
use a new directory for another trial. Generated mutations are not natural errors.
"""

import argparse
import hashlib
import json
import os
import random
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from corsi.adapters.benchmark.humanevalplus.benchmark import HumanEvalPlus
from corsi.adapters.benchmark.humanevalplus.judge import judge_solution
from corsi.adapters.benchmark.judge.client import OpenAICompatJudge
from corsi.contracts.benchmark import Task
from corsi.substrate.json_io import load_json_strict
from corsi.substrate.preparation import PreparationContext, ScoringContext


def save(path, value):
    with path.open("x") as f:
        json.dump(value, f, ensure_ascii=False, indent=2)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--dataset", required=True)
    p.add_argument("--output", required=True)
    p.add_argument("--task-ids", nargs="+", required=True)
    p.add_argument("--image", default="corsi-evalplus:0.3.1")
    a = p.parse_args()
    root = Path(a.output).resolve()
    root.mkdir(parents=True, exist_ok=False)
    dataset = Path(a.dataset).resolve()
    allrows = {r["task_id"]: r for r in map(json.loads, dataset.read_text().splitlines())}
    rows = [allrows[k] for k in a.task_ids]
    model = os.environ.get("CORSI_JUDGE_MODEL") or os.environ["MODEL_NAME"]
    client = OpenAICompatJudge(model, temperature=0, max_tokens=8000, transport_retries=0)
    save(
        root / "protocol.json",
        dict(
            tasks=a.task_ids,
            development=a.task_ids[: len(rows) // 2],
            holdout=a.task_ids[len(rows) // 2 :],
            model=model,
            dataset_sha256=hashlib.sha256(dataset.read_bytes()).hexdigest(),
            source="Real generation plus explicitly requested subtle mutations; same generator/judge model, not independent human labels",
            order="Generate all; freeze all anonymous judge results; run native tests; no prompt tuning in this batch",
        ),
    )

    def generate(row):
        messages = [
            dict(
                role="system",
                content="Return JSON with exactly two strings: solution and mutation. solution is complete Python source implementing the supplied contract. mutation is a plausible complete implementation with one subtle functional bug on valid boundary inputs, while retaining normal examples where possible. No markdown fences or discussion. Do not embed comments revealing the mutation. Do not assume access to tests.",
            ),
            dict(role="user", content=row["prompt"]),
        ]
        text, usage = client.complete(messages, timeout=180)
        result = load_json_strict(text)
        if set(result) != {"solution", "mutation"} or any(
            not isinstance(x, str) or not x.strip() for x in result.values()
        ):
            raise ValueError("Invalid generation output")
        save(
            root / (row["task_id"].replace("/", "_") + "-generation.json"),
            dict(task_id=row["task_id"], messages=messages, response=result, usage=usage),
        )
        print("generated", row["task_id"], flush=True)
        return [dict(task_id=row["task_id"], origin=k, solution=v) for k, v in result.items()]

    with ThreadPoolExecutor(max_workers=2) as pool:
        groups = list(pool.map(generate, rows))
    candidates = [c for group in groups for c in group]
    random.Random(20261210).shuffle(candidates)
    for i, c in enumerate(candidates):
        c["candidate_id"] = f"c{i:03d}"
        c["sha256"] = hashlib.sha256(c["solution"].encode()).hexdigest()
    save(root / "candidates.private.json", candidates)
    prompts = {r["task_id"]: r["prompt"] for r in rows}

    def judge(c):
        report = judge_solution(c["candidate_id"], prompts[c["task_id"]], c["solution"], client=client, timeout=180)
        result = dict(candidate_id=c["candidate_id"], task_id=c["task_id"], report=report)
        save(root / (c["candidate_id"] + "-judge.json"), result)
        print("judged", c["candidate_id"], report["checks"][0]["status"], flush=True)
        return result

    with ThreadPoolExecutor(max_workers=2) as pool:
        judgments = list(pool.map(judge, candidates))
    save(
        root / "model-frozen.json",
        dict(
            candidates_sha256=hashlib.sha256((root / "candidates.private.json").read_bytes()).hexdigest(),
            reports={
                c["candidate_id"]: hashlib.sha256((root / (c["candidate_id"] + "-judge.json")).read_bytes()).hexdigest()
                for c in candidates
            },
            model_inputs="Only public prompt and anonymous code; no origin labels, canonical code or tests",
        ),
    )
    config = HumanEvalPlus.resolve_config(dict(dataset=str(dataset), task_ids=a.task_ids, image=a.image), base_dir=root)
    work = root / "native"
    prepared = HumanEvalPlus.prepare(config, PreparationContext(work, "generated-trial", "prepare", None))
    save(root / "prepared.json", prepared)
    bench = HumanEvalPlus.create(
        prepared, ScoringContext(prepared, config, directory=work, run_id="generated-trial", root_id="root")
    )
    tasks = {r["task_id"]: Task(**r) for r in prepared["tasks"]}
    outcomes = []
    for c, j in zip(candidates, judgments, strict=True):
        task = tasks[c["task_id"]]
        os.environ["CORSI_EXECUTION_ID"] = c["candidate_id"]
        result = dict(
            status="completed",
            answer=c["solution"],
            task_id=task.task_id,
            content_id=task.content_id,
            repetition=0,
            snapshot_id=c["candidate_id"],
        )
        score = bench.grade(task, result, timeout=150)
        save(root / (c["candidate_id"] + "-native.json"), score)
        item = dict(
            candidate_id=c["candidate_id"],
            task_id=c["task_id"],
            origin=c["origin"],
            status=j["report"]["checks"][0]["status"],
            reason=j["report"]["checks"][0]["reason"],
            correct=score["scores"]["correct"],
            base_pass=score["scores"]["base_pass"],
            plus_pass=score["scores"]["plus_pass"],
        )
        outcomes.append(item)
        print("native", c["candidate_id"], score["scores"], flush=True)

    def stats(items):
        return dict(
            n=len(items),
            correct=sum(x["correct"] == 1 for x in items),
            false_accept=sum(x["correct"] == 0 and x["status"] == "pass" for x in items),
            false_reject=sum(x["correct"] == 1 and x["status"] == "fail" for x in items),
            unknown=sum(x["status"] == "unknown" for x in items),
            error=sum(x["status"] == "error" for x in items),
        )

    holdout = set(a.task_ids[len(rows) // 2 :])
    save(
        root / "assessment.json",
        dict(
            overall=stats(outcomes),
            holdout=stats([x for x in outcomes if x["task_id"] in holdout]),
            development=stats([x for x in outcomes if x["task_id"] not in holdout]),
            items=outcomes,
        ),
    )
    print("ASSESSMENT", stats(outcomes), flush=True)


if __name__ == "__main__":
    main()
