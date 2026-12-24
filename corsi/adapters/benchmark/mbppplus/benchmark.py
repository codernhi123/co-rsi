"""Frozen MBPP+ evaluation, using only the pinned EvalPlus release."""

import hashlib
import json
from pathlib import Path

from corsi.adapters.benchmark.evalplus.benchmark import EvalPlusBenchmark
from corsi.adapters.benchmark.evalplus.official import evaluate_solution, runner_bundle
from corsi.adapters.benchmark.mbpp.data import ROLES
from corsi.contracts.benchmark import metric
from corsi.substrate.configuration import fields, text

RUNNER = Path(__file__).with_name("runner.py")
SHA256 = "b54e762755248ca411b523c917fa9f93c07b5ff2966bf60b3917b853926a3dad"


class MBPPPlus(EvalPlusBenchmark):
    namespace = "mbppplus"
    label = "MBPP+"
    empty_plus_id = "Mbpp/793"
    grader_id = "mbppplus:v0.2.0:evalplus-0.3.1:v1"
    metrics = {
        "correct": metric("correct", "Both MBPP+ suites pass", failure_score=0),
        "base_pass": metric("base_pass", "EvalPlus MBPP base tests pass", failure_score=0),
        "plus_pass": metric("plus_pass", "EvalPlus MBPP additional tests pass", failure_score=0),
    }

    @classmethod
    def resolve_config(cls, config, *, base_dir):
        value = fields(
            config, {"scope": "mbpp_test", "split": "test", "task_splits": None}, required=("dataset", "image")
        )
        if value["scope"] not in ("mbpp_test", "full") or value["split"] != "test" or value["task_splits"] is not None:
            raise ValueError("MBPP+ requires a frozen test scope: mbpp_test or full")
        value["dataset"] = str((Path(base_dir) / text(value["dataset"], "dataset")).resolve())
        text(value["image"], "image")
        return value

    @classmethod
    def read_records(cls, config):
        raw = Path(config["dataset"]).read_bytes()
        if hashlib.sha256(raw).hexdigest() != SHA256:
            raise ValueError("Expected the official uncompressed MbppPlus v0.2.0 JSONL")
        records = {}
        for line in raw.splitlines():
            # Mbpp/404 includes non-finite inputs. Keep the private archive strict JSON.
            row = json.loads(line, parse_constant=lambda value: {"__evalplus_float__": value})
            key = row["task_id"]
            if key == cls.empty_plus_id and row["plus_input"] == {}:
                row["plus_input"] = []
            if config["scope"] == "full" or int(key.removeprefix("Mbpp/")) in ROLES["test"]:
                records[key] = row
        return records, list(records)

    @staticmethod
    def runner_source():
        return runner_bundle(RUNNER)

    @classmethod
    def evaluate(cls, row, solution, *, runner_bytes=None, **kwargs):
        if runner_bytes is None:
            runner_bytes = cls.runner_source()
        row = json.loads(json.dumps(row, allow_nan=False), object_hook=_restore_float)
        return evaluate_solution(
            row,
            solution,
            runner_bytes=runner_bytes,
            schema="mbppplus.native.v1",
            empty_plus_id=cls.empty_plus_id,
            **kwargs,
        )


def _restore_float(obj):
    if set(obj) == {"__evalplus_float__"}:
        return float(obj["__evalplus_float__"])
    return obj
