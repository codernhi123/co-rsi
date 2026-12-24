"""Score one frozen EvalPlus-format JSONL without model calls."""

import argparse
import hashlib
import json
import sys
from pathlib import Path

from corsi.adapters.benchmark.evalplus.official import MAX_SOLUTION_BYTES, image_identity
from corsi.adapters.benchmark.mbppplus import benchmark
from corsi.adapters.benchmark.mbppplus.benchmark import MBPPPlus
from corsi.substrate.json_io import load_json_strict, write_json_record


def read_solutions(path, records):
    answers = {}
    for number, line in enumerate(path.read_bytes().splitlines(), start=1):
        try:
            item = load_json_strict(line)
        except ValueError:
            raise ValueError(f"Invalid JSON on solution line {number}") from None
        if not isinstance(item, dict) or not isinstance(item.get("task_id"), str):
            raise ValueError(f"Expected an object with a string task_id on solution line {number}")
        key = item["task_id"]
        if key not in records or key in answers or not isinstance(item.get("solution"), str):
            raise ValueError(f"Expected a unique selected ID and string solution on line {number}")
        try:
            size = len(item["solution"].encode("utf-8"))
        except UnicodeEncodeError:
            raise ValueError(f"Invalid UTF-8 source on line {number}") from None
        if size > MAX_SOLUTION_BYTES:
            raise ValueError(f"Solution on line {number} exceeds 1 MiB in UTF-8")
        answers[key] = item["solution"]
    return answers


def score(config, solutions, output):
    records, ids = MBPPPlus.read_records(config)
    answers = read_solutions(solutions, records)
    if not answers:
        raise ValueError("Empty solution file")
    runner_bytes = MBPPPlus.runner_source()
    image = image_identity(config["image"])
    totals = dict.fromkeys(MBPPPlus.metrics, 0)
    with output.open("x", encoding="utf-8") as stream:
        for key in ids:
            if key not in answers:
                continue
            outcome = MBPPPlus.evaluate(
                records[key], answers[key], runner_bytes=runner_bytes, image=image, timeout=MBPPPlus.grading_timeout
            )
            for metric in totals:
                totals[metric] += outcome["scores"][metric]
            write_json_record(stream, outcome)
            stream.flush()
        summary = dict(
            scope=config["scope"],
            image=image,
            dataset_sha256=benchmark.SHA256,
            runner_sha256=hashlib.sha256(runner_bytes).hexdigest(),
            selected=len(ids),
            scored=len(answers),
            coverage=len(answers) / len(ids),
            mean_over_scored={key: value / len(answers) for key, value in totals.items()},
        )
        write_json_record(stream, {"summary": summary})
    return summary


def export_prompts(config, output):
    records, ids = MBPPPlus.read_records(config)
    with output.open("x", encoding="utf-8") as stream:
        for key in ids:
            public = {field: records[key][field] for field in ("task_id", "prompt", "entry_point")}
            write_json_record(stream, public)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", required=True)
    parser.add_argument("--image", default="corsi-evalplus:0.3.1")
    parser.add_argument("--scope", choices=("mbpp_test", "full"), default="mbpp_test")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--solutions", type=Path)
    mode.add_argument("--export-prompts", action="store_true")
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    config = MBPPPlus.resolve_config(
        dict(dataset=args.dataset, image=args.image, scope=args.scope), base_dir=Path.cwd()
    )
    if args.export_prompts:
        export_prompts(config, args.output)
        return 0
    summary = score(config, args.solutions, args.output)
    json.dump(summary, sys.stdout)
    return 0 if summary["coverage"] == 1 else 2


if __name__ == "__main__":
    raise SystemExit(main())
