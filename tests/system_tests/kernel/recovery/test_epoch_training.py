# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Epoch tail evaluation and sampler overrides across a checkpoint branch."""

from random import Random

import pytest

from corsi.kernel.assembly import create_run, resume_run
from corsi.kernel.checkpoint.branch import create
from corsi.kernel.evaluation.evaluation_records import EvaluationRecorder
from corsi.kernel.recipe import normalize_recipe
from corsi.report.reporting import read_report
from tests.support.recipe_components import Benchmark

pytestmark = pytest.mark.replay_e2e


@pytest.mark.usefixtures("direct_evaluation")
def test_public_runner_epoch_tail_and_branch_sampler_override(recipe_config, tmp_path):
    recipe_config["evaluation"]["benchmark"].update(module=__name__, name="EpochBenchmark")
    recipe_config["orchestrator"]["operators"]["rollout"] = dict(
        module="corsi.orchestration.operator.rollout.epoch_batch",
        name="EpochBatchSampler",
        config=dict(batch_size=2, num_epochs=2, seed=42),
    )
    # The sampler tests cover the transition between complete epochs. Here the
    # runner needs to deliver one full batch and its tail before branching.
    recipe_config["loop"]["max_attempts"] = 2
    recipe = normalize_recipe(recipe_config, base_dir=tmp_path)
    directory = tmp_path / "run"
    with create_run(recipe, run_dir=directory) as run:
        result = run.run()
        assert result["reason"] == "attempt_limit"
        evaluations = read_report(directory)["evaluations"]
        train = [e for e in evaluations if e["split"] == "train"]
        assert [e["planned"] for e in train] == [2, 1]
        ids = [task[0] for e in train for task in e["conditions"]["tasks"]]
        assert len(ids) == len(set(ids)) == 3
        assert set(ids) == {f"train-{i}" for i in range(3)}
        assert not any(e["split"] == "test" for e in evaluations)
    branched = tmp_path / "different-sampler"
    create(
        directory,
        branched,
        selection=dict(source_run_id=result["run_id"], checkpoint_id="round:1"),
        overrides={
            "loop": {"max_attempts": 2},
            "orchestrator": {"operators": {"rollout": {"config": {"batch_size": 1, "seed": 100}}}},
        },
    )
    with resume_run(branched) as run:
        assert run.run()["reason"] == "attempt_limit"
        report = EvaluationRecorder(run._kernel.archive).load("attempt-1:train")[-1]["report"]
        assert len(report["conditions"]["tasks"]) == 1
        tasks = ["train-0", "train-1", "train-2"]
        Random(100).shuffle(tasks)
        assert report["conditions"]["tasks"][0][0] == tasks[1]


class EpochBenchmark(Benchmark):
    @classmethod
    def prepare(cls, config, context):
        result = super().prepare(config, context)
        original = next(task for task in result["tasks"] if task["split"] == "train")
        result["tasks"] = [t for t in result["tasks"] if t["split"] != "train"] + [
            dict(original, task_id=f"train-{i}", content_id=f"train-content-{i}") for i in range(3)
        ]
        return result
