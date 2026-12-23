# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Offline AppWorld API substitute; production session and process protocol are real."""

import io
import json
import sys
from contextlib import redirect_stdout
from pathlib import Path
from types import ModuleType, SimpleNamespace

PROJECT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(PROJECT)]

from corsi.adapters.benchmark.appworld import session  # noqa: E402

ROOT = None


def update_root(directory):
    global ROOT
    ROOT = Path(directory)


class World:
    def __init__(self, **kwargs):
        self.namespace = dict(counter=0)
        self.output_checkpoints_directory = ROOT / "checkpoints"

    def save_state(self, state_id):
        directory = self.output_checkpoints_directory / state_id
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "counter.json").write_text(json.dumps(dict(counter=self.namespace["counter"])))
        return state_id

    def execute(self, code):
        output = io.StringIO()
        with redirect_stdout(output):
            exec(code, self.namespace)
        return output.getvalue()

    def evaluate(self):
        passed = int(self.namespace["counter"] == 2)
        return SimpleNamespace(success=bool(passed), num_tests=1, pass_count=passed, fail_count=1 - passed)

    def close(self):
        pass


if __name__ == "__main__":
    fake = ModuleType("appworld")
    fake.AppWorld = World
    fake.update_root = update_root
    sys.modules["appworld"] = fake
    evaluator = ModuleType("appworld.evaluator")

    def evaluate_task(task_id, experiment_name):
        value = json.loads(
            (ROOT / f"experiments/outputs/{experiment_name}/tasks/{task_id}/dbs/counter.json").read_text()
        )
        passed = int(value["counter"] == 2)
        return SimpleNamespace(success=bool(passed), num_tests=1, pass_count=passed, fail_count=1 - passed)

    evaluator.evaluate_task = evaluate_task
    sys.modules["appworld.evaluator"] = evaluator
    session.version = lambda distribution: "0.1.3.post1"
    request = json.loads(sys.stdin.buffer.read())
    session.grade(request) if request.get("operation") == "grade" else session.serve(request)
