# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Grade an existing operator project through the same Benchmark used by RSI."""

import argparse
import json
import sys
import time
from pathlib import Path

import yaml

from corsi.adapters.benchmark.cannbench.benchmark import CannBench
from corsi.adapters.target.cannbench.execution import CannBenchExecution
from corsi.adapters.shared.project_bundle import digest, pack
from corsi.contracts.benchmark import Task
from corsi.kernel.evaluation.evaluator import _execution_result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True, help="Benchmark config YAML")
    parser.add_argument("--project", type=Path, required=True, help="Source directory or tar.gz")
    parser.add_argument("--run-dir", type=Path, required=True, help="New evidence directory")
    args = parser.parse_args(argv)
    config = CannBench.resolve_config(
        yaml.safe_load(args.config.read_text(encoding="utf-8")),
        base_dir=args.config.resolve().parent,
    )
    prepared = CannBench.prepare(config, None)
    tasks = [Task(**record) for record in prepared["tasks"]]
    if len(tasks) != 1 or config["mode"] != "official":
        parser.error("Select exactly one operator in official mode")
    directory = args.run_dir.resolve()
    directory.mkdir(parents=True, exist_ok=False)
    data = pack(args.project) if args.project.is_dir() else args.project.read_bytes()
    (directory / "project.tar.gz").write_bytes(data)
    (directory / "preparation.json").write_text(json.dumps(prepared, indent=2), encoding="utf-8")
    conditions = prepared["conditions"]
    benchmark = CannBench(
        directory, directory.name, config, conditions["execution"]["dataset_revision"],
        conditions["grader_id"], conditions["runtime_id"],
    )
    task = tasks[0]
    project = dict(path="project.tar.gz", sha256=digest(data))
    started = time.monotonic()
    snapshot_id = "standalone-project-" + digest(data)
    executor = CannBenchExecution(
        directory, directory.name, config, conditions["execution"]["dataset_revision"],
        conditions["grader_id"], conditions["runtime_id"],
    )
    receipt = executor.score_project(
        snapshot_id, task, data, project, timeout=config["eval"]["timeout"],
    )
    execution = _execution_result(dict(
        status="completed", output={"project": project}, elapsed=time.monotonic() - started,
        score_receipt=receipt, artifacts=receipt["artifacts"],
    ), task, snapshot_id, None)
    result = benchmark.grade(task, execution, timeout=60)
    result.update(task_id=task.task_id, elapsed_seconds=time.monotonic() - started)
    (directory / "result.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    sys.stdout.write(json.dumps(result, indent=2) + "\n")
