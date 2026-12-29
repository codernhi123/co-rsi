# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Drive installed search APIs with the same external Target as the CLI scenario."""

import json
import os
import sys
import time
from functools import partial
from pathlib import Path

from corsi.application.broker_environment import connection

from corsi.contracts.models import DiagnosisReport, OperatorContext
from corsi.kernel.dispatch.worker import ExecutionUncertain
from corsi.kernel.recipe import load_recipe
from corsi.kernel.state.run import create_run, resume_run


class Search:
    def recover(self, runtime, root):
        return True

    def run(self, runtime, root):
        branches = {}
        for label in ("A", "B"):
            attempt = "attempt-" + label.lower()
            runtime.start(attempt, parent=root)
            changed = runtime.call(
                runtime.operators.optimize,
                key=f"edit-{label}",
                stage_input=dict(
                    attempt=attempt,
                    parent=root,
                    ctx=OperatorContext(call_id=attempt),
                    diagnosis=DiagnosisReport(root, f"branch {label}"),
                    history=(),
                ),
            )
            conditions = runtime._kernel.formal_evaluation_conditions("train")
            runtime.record_candidate(attempt, root, changed, {"conditions": conditions})
            branches[label] = changed["snapshot_id"]

        def evaluation(key, snapshot, task):
            return dict(kind="evaluation", key=key, snapshot_id=snapshot, split="train", task_ids=[task])

        search = runtime.search(
            "broker-acceptance",
            [
                evaluation("A", branches["A"], "train-a"),
                evaluation("B", branches["B"], "train-b"),
            ],
        )
        if search.index == 0:
            (a,) = search.wait_completed()
            assert a.key == "A" and a.value["metrics"]["score"] == 1
            search.commit(
                state={"evaluated": ["A"]},
                successors=[evaluation("C", a.value["snapshot_id"], "train-a")],
                cancel=["B"],
            )
        if search.index == 1:
            (c,) = search.wait_completed()
            assert c.key == "C" and c.value["metrics"]["score"] == 1
            search.commit(state={"evaluated": [*search.state["evaluated"], c.key]})
        assert search.state == {"evaluated": ["A", "C"]}
        search.drain_cancelled()
        return runtime.finish_selected("search_done", [], None)


if __name__ == "__main__":
    recipe_file, output, mode = sys.argv[1:]
    root = Path(output)
    environment = partial(connection, root=root, offline=True, cancelled=lambda: False)

    def checkpoint(label):
        if mode == "interrupt" and label == "search:decision-committed":
            os._exit(82)

    deadline = time.monotonic() + 15
    while True:
        try:
            context = (
                create_run(load_recipe(recipe_file), run_dir=root, execution_environment=environment)
                if mode == "interrupt"
                else resume_run(root, execution_environment=environment)
            )
            with context as run:
                run._kernel.orchestrator = Search()
                run._kernel.checkpoint = checkpoint
                result = run.run()
                break
        except ExecutionUncertain:
            if mode == "interrupt" or time.monotonic() >= deadline:
                raise
            time.sleep(0.05)
    print(json.dumps(result))
