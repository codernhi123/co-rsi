# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""The first failed ACE rollout keeps its parent in the public run view."""

import pytest

from corsi.algorithm.ace.operators.rollout.ace_task_stream_sampler import ACETaskStreamSampler
from corsi.kernel.assembly import create_run
from corsi.kernel.recipe import normalize_recipe
from tests.system_tests.algorithm.ace.ace_recipe import ace_recipe

pytestmark = pytest.mark.replay_e2e


class FailingRollout(ACETaskStreamSampler):
    def plan_rollout(self, parent, tasks, cached, ctx):
        raise ValueError("Unusable initial rollout")


@pytest.mark.usefixtures("local_component_checks")
def test_first_ace_rollout_failure_preserves_parent_in_run_view(recipe_config, tmp_path):
    config = ace_recipe(recipe_config, tmp_path, "online")
    config["loop"]["max_attempts"] = 1
    config["orchestrator"]["operators"]["rollout"] = dict(
        module=__name__,
        name="FailingRollout",
    )

    with create_run(normalize_recipe(config, base_dir=tmp_path), run_dir=tmp_path / "run") as run:
        result = run.run()
        assert result["selected_version"] == run.root_id
        (node,) = run.candidates(status="failed")
        assert node["parent_snapshot_id"] == run.root_id
        assert set(node["stages"]) == {"rollout"}
        start = run._kernel.archive.get("attempt-0-reflection-0:start")["event"]
        assert start["parent"]["snapshot_id"] == run.root_id
    assert not (tmp_path / "model.jsonl").exists()
