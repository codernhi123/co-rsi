# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""A specialist loses on mean dev but remains selectable for GEPA."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore
from tests.support.paths import PROJECT
from tests.support.recipe_components import (
    Benchmark as BaseBenchmark,
)
from tests.support.recipe_components import (
    OfflineModel as BaseModel,
)
from tests.support.recipe_components import (
    Target as BaseTarget,
)
from tests.support.recipe_components import (
    Usage,
)


class Benchmark(BaseBenchmark):
    @classmethod
    def prepare(cls, config, context):
        value = super().prepare(config, context)
        gate = next(t for t in value["tasks"] if t["split"] == "val")
        value["tasks"] = [t for t in value["tasks"] if t["split"] != "val"] + [
            dict(gate, task_id=f"g{i}", content_id=f"g{i}") for i in range(2)
        ]
        return value


class Target(BaseTarget):
    def execute(self, snapshot_id, task, *, timeout):
        directory = Path(self.runtime["directory"])
        text = (
            SnapshotStore(directory, FileRules(lambda _: True, "test"))
            .load(snapshot_id)
            .files["prompts/system.md"]
            .content.decode()
        )
        train = dict(root=0, specialist=0.5, tie=0, best=1)
        dev = dict(root=(1, 0), specialist=(0, 0.8), tie=(0, 0), best=(1, 1))
        if task.split == "train":
            score = train[text]
        elif task.split == "val":
            score = dev[text][int(task.task_id[-1])]
        else:
            score = dev[text][0]
        with (directory / "target-calls.jsonl").open("a") as stream:
            stream.write(json.dumps(dict(snapshot=snapshot_id, task=task.task_id)) + "\n")
        return dict(status="completed", output=score, elapsed=0.01)


class Model(BaseModel):
    async def invoke(self, *, messages):
        data = json.loads(messages[1]["content"])
        previous = self.log.read_text().splitlines() if self.log.exists() else []
        if "rollout" in data:
            response = dict(
                summary="Train evidence supports a revised instruction",
                findings=[
                    dict(
                        observation="Train output is recorded",
                        hypothesis="Instructions may be improved",
                        task_ids=[data["rollout"]["items"][0]["task_id"]],
                        paths=["prompts/system.md"],
                        components=["instruction"],
                        insufficient_evidence="No causal guarantee",
                    )
                ],
            )
        else:
            index = sum("rollout" not in json.loads(json.loads(line)[1]["content"]) for line in previous)
            response = dict(
                operations=[
                    dict(
                        op="write",
                        path="prompts/system.md",
                        content=["specialist", "tie", "best"][index],
                    )
                ]
            )
        with self.log.open("a") as stream:
            stream.write(json.dumps(messages) + "\n")
        return SimpleNamespace(content=json.dumps(response), usage_metadata=Usage(), response_model="offline")


@pytest.fixture
def gepa_config(recipe_config, tmp_path):
    config = recipe_config
    overlay = yaml.safe_load((PROJECT / "corsi/algorithm/gepa/recipe.yaml").read_text())
    config["orchestrator"] = overlay["orchestrator"]
    config["orchestrator"]["config"] = dict(overlay["orchestrator"]["config"], max_metric_calls=14)
    config["loop"].update(overlay["loop"])
    seed = tmp_path / "seed/prompts/system.md"
    seed.parent.mkdir(parents=True)
    seed.write_text("root")
    config["target"]["include"] = ["prompts/system.md"]
    config["scope"]["editable"] = ["prompts/system.md"]
    config["target"]["adapter"] = dict(module="tests.unit_tests.algorithm.gepa.gepa_scoring", name="Target")
    config["evaluation"]["benchmark"]["module"] = "tests.unit_tests.algorithm.gepa.gepa_scoring"
    config["worker"]["client"] = dict(module="tests.unit_tests.algorithm.gepa.gepa_scoring", name="Model")
    return config


class DuplicateModel(BaseModel):
    async def invoke(self, *, messages):
        if "rollout" in json.loads(messages[1]["content"]):
            return await Model.invoke(self, messages=messages)
        response = dict(operations=[dict(op="write", path="prompts/system.md", content="root\r\n")])
        return SimpleNamespace(content=json.dumps(response), usage_metadata=Usage(), response_model="offline")
