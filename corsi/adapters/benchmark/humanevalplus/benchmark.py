"""Native HumanEval+ Recipe adapter."""

from pathlib import Path

from corsi.adapters.benchmark.evalplus.benchmark import EvalPlusBenchmark
from corsi.adapters.benchmark.evalplus.official import runner_bundle
from corsi.contracts.benchmark import metric
from corsi.substrate.configuration import fields, text
from corsi.substrate.json_io import load_json_strict

from .official import RUNNER, evaluate_solution


class HumanEvalPlus(EvalPlusBenchmark):
    namespace = "humanevalplus"
    label = "HumanEval+"
    grader_id = "humanevalplus:evalplus-0.3.1:v1"
    descriptions = (
        ("correct", "All original and enhanced tests pass"),
        ("base_pass", "All original HumanEval tests pass"),
        ("plus_pass", "All enhanced HumanEval+ tests pass"),
    )
    metrics = {key: metric(key, description, failure_score=0) for key, description in descriptions}

    @classmethod
    def resolve_config(cls, config, *, base_dir):
        value = fields(config, {"split": "val", "task_splits": None}, required=("dataset", "task_ids", "image"))
        value["dataset"] = str((Path(base_dir) / text(value["dataset"], "dataset")).resolve())
        text(value["image"], "image")
        if value["split"] not in {"train", "val", "test"}:
            raise ValueError("Invalid split")
        ids = value["task_ids"]
        if not isinstance(ids, list) or not ids:
            raise ValueError("Explicit unique task IDs required")
        if any(not isinstance(x, str) or not x for x in ids) or len(set(ids)) != len(ids):
            raise ValueError("Explicit unique task IDs required")
        splits = value["task_splits"]
        if splits is not None:
            if (
                not isinstance(splits, dict)
                or set(splits) != set(ids)
                or any(v not in {"train", "val", "test"} for v in splits.values())
            ):
                raise ValueError("task_splits must assign exactly every selected task to train/val/test")
        return value

    @classmethod
    def read_records(cls, config):
        records = {}
        for line in Path(config["dataset"]).read_text().splitlines():
            row = load_json_strict(line)
            if row["task_id"] in records:
                raise ValueError("Duplicate dataset task")
            records[row["task_id"]] = row
        return records, config["task_ids"]

    @staticmethod
    def runner_source():
        return runner_bundle(RUNNER)

    @staticmethod
    def evaluate(row, solution, **kwargs):
        return evaluate_solution(row, solution, **kwargs)
