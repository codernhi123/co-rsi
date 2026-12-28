# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Rescore archived answers in a separate interpreter using a selected checkout."""

import importlib
import importlib.util
import json
import sys
from contextlib import redirect_stdout
from pathlib import Path


def require(condition, message):
    if not condition:
        raise ValueError(message)


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load {name} from {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def raw_rows(name, root):
    if name == "aime":
        rows = {}
        for year in (2025, 2026):
            for row in json_lines(root / f"aime{year}.jsonl"):
                rows[f"aime{year}:{row['id']}"] = dict(row, native_year=year)
        return rows

    rows = {}
    for split in ("train", "dev", "test"):
        if name == "searchqa":
            records = json_lines(root / f"{split}.jsonl")
        else:
            import pyarrow.parquet as pq

            records = pq.read_table(root / f"{split}.parquet").to_pylist()
        rows.update((row["id"], row) for row in records)
    return rows


def json_lines(path):
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            yield json.loads(line)


def archive_grader(checkout, name, scoring, year):
    classes = dict(
        aime="AIME", searchqa="SearchQA", hotpotqa="HotpotQA", nq="NQ", triviaqa="TriviaQA", musique="MuSiQue"
    )
    class_name = classes.get(name)
    require(class_name is not None, f"Unsupported reference benchmark: {name}")
    reference = importlib.import_module(f"flashrsi.benchmarks.{name}")
    benchmark_class = getattr(reference, class_name)
    config = dict(name=name)
    if name == "aime":
        config["year"] = year
    elif name in ("nq", "triviaqa"):
        config.update(_prepared_mrqa=True, scoring="text_em_f1")
    elif name == "searchqa":
        config["scoring"] = "text_em_f1"
        if scoring == "skillopt_hard_f1":
            support = load_module("flashrsi_baseline_searchqa", checkout / "scripts/_searchqa_experiment_support.py")
            benchmark_class = support.ExperimentSearchQA

    if name in ("nq", "triviaqa"):
        from flashrsi.benchmarks.searchqa import SearchQA

        class PreparedQA(SearchQA):
            @classmethod
            def from_archive(cls, row, split):
                # Prepared MRQA rows follow the reference SearchQA schema.
                return cls._task_from_row(row, split)

        row_reader = PreparedQA.from_archive
    else:
        row_reader = None

    class ArchivedBenchmark(benchmark_class):
        def __init__(self):
            super().__init__(config)
            # The reference grade() requires a loaded split and registered task IDs.
            # Populate these from the archived rows without downloading another split.
            self._splits = {}
            self._tasks_by_id = {}

        def archived_task(self, row, split):
            if row_reader is not None:
                task = row_reader(row, split)
            else:
                task = self._task_from_row(row, split)
            self._tasks_by_id[task.task_id] = task
            return task

    return ArchivedBenchmark()


def last_answer(calls):
    for call in reversed(calls):
        if call.get("stage") != "execute" or call.get("error"):
            continue
        result = call.get("result")
        if result:
            return result["output"]["answer"]
    raise ValueError("Graded task lacks execution output")


def rescore(directory, checkout, benchmark, prefix, separator):
    load_module("flashrsi", checkout / "flashrsi/__init__.py")
    from flashrsi.core import Trajectory

    name, scoring = benchmark["name"], benchmark["scoring"]
    rows = raw_rows(name, directory / "input/dataset/raw")
    graders = {}
    checked, failures = 0, 0
    for folder in (directory / "run/evaluations").iterdir():
        facts = [json.loads(p.read_bytes()) for p in sorted(folder.glob("*.json"), key=lambda p: int(p.stem))]
        if not facts or facts[-1].get("kind") != "report":
            continue
        evaluation = facts[-1]["report"]
        for item in evaluation["items"]:
            if item["status"] != "graded":
                require(item["scores"]["correct"] == 0, "Failed task must retain zero score")
                failures += 1
                continue
            answer = last_answer(item["calls"])
            task_id = item["task_id"]
            row = rows.get(task_id)
            require(row is not None, f"Missing archived row for {task_id}")
            year = row.get("native_year")
            if year not in graders:
                graders[year] = archive_grader(checkout, name, scoring, year)
            bench = graders.get(year)
            if name == "searchqa":
                context, _, question = row["input"][len(prefix):].rpartition(separator)
                row = dict(id=task_id, question=question, context=context, answers=row["answers"])
            task = bench.archived_task(row, evaluation["split"])
            other = bench.grade((Trajectory(task=task, output=answer),))[0].metrics
            key = "hard" if scoring == "skillopt_hard_f1" else "exact_match"
            expected = dict(correct=other["accuracy"]) if name == "aime" else {k: other[k] for k in (key, "f1")}
            require(
                all(abs(item["scores"][k] - value) < 1e-12 for k, value in expected.items()),
                "Reference score differs",
            )
            checked += 1
    require(checked + failures > 0, "No completed evaluations to rescore")
    return dict(independent_score_checks=checked, failures_retained_zero=failures)


def _main():
    request = json.load(sys.stdin)
    try:
        # Reference packages may emit progress while loading or scoring.
        with redirect_stdout(sys.stderr):
            result = rescore(
                Path(request["directory"]),
                Path(sys.argv[1]),
                request["benchmark"],
                request["prefix"],
                request["separator"],
            )
    except (ImportError, KeyError, OSError, ValueError) as exc:
        return str(exc)
    json.dump(result, sys.stdout)
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
