# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""A fatal Target error cancels managed execution in a sibling evaluation."""

import json
import time
from pathlib import Path

import pytest

from corsi.kernel.assembly import create_run
from corsi.kernel.dispatch.worker import decode
from corsi.kernel.evaluation.evaluator import AdapterError, Task
from corsi.kernel.recipe import normalize_recipe
from tests.support.recipe_components import Target


class CoordinatedTarget(Target):
    def execute(self, snapshot_id, task, *, timeout):
        marker = Path(self.runtime["directory"]) / "sibling-started"
        if task.task_id == "fatal":
            until = time.monotonic() + timeout
            while not marker.exists():
                if time.monotonic() >= until:
                    raise AssertionError("Sibling evaluation did not start")
                time.sleep(0.01)
            raise AdapterError("Controlled shared evaluation failure", fatal=True)
        marker.touch()
        time.sleep(30)
        return super().execute(snapshot_id, task, timeout=timeout)


@pytest.mark.usefixtures("local_component_checks")
def test_shared_evaluation_failure_stops_and_reaps_inflight_sibling(recipe_config, tmp_path):
    recipe_config["target"]["adapter"] = dict(module=__name__, name="CoordinatedTarget")
    recipe_config["evaluation"]["execution_timeout"] = 20
    recipe_config["loop"]["scheduling"] = {"quotas": {"search": {"frontier": 2}, "compute": {"slots": 2}}}
    directory = tmp_path / "run"
    with create_run(normalize_recipe(recipe_config, base_dir=tmp_path), run_dir=directory) as run:
        kernel = run._kernel
        requests = [
            dict(
                evaluation_id=key,
                snapshot_id=run.root_id,
                split="val",
                tasks_override=(Task(task, task, "val", {}),),
            )
            for key, task in (("first", "fatal"), ("second", "sibling"))
        ]
        with pytest.raises(RuntimeError, match="Shared evaluation facility failed"):
            kernel.evaluate_many(requests, parallelism=2)
        assert (directory / "sibling-started").is_file()
        kernel.executor.reconcile()
        assert not kernel.coordinator.calls and not kernel.coordinator.executions
        (finished,) = [
            path
            for path in kernel.executor.directory.glob("*/finished.json")
            if json.loads(path.read_bytes())["status"] == "cancelled"
        ]
        request = json.loads(finished.with_name("request.json").read_bytes())
        assert request["method"] == "execute"
        assert decode(request["args"])[1].task_id == "sibling"
        cancelled = json.loads(finished.read_bytes())
        assert cancelled["termination"]["confirmed"]
        assert not cancelled["termination"]["residual"]
