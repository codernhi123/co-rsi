# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Prepare the offline ACE recipe for both pipeline and checkpoint tests."""

import json
from pathlib import Path
from types import SimpleNamespace

import yaml

from corsi.algorithm.ace.playbook import MARKER
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore
from tests.support.paths import PROJECT
from tests.support.recipe_components import OfflineModel as BaseModel
from tests.support.recipe_components import Target as BaseTarget
from tests.support.recipe_components import Usage


def ace_recipe(recipe_config, tmp_path, mode):
    config = recipe_config
    overlay = yaml.safe_load((PROJECT / "corsi/algorithm/ace/recipe.yaml").read_text())
    config["orchestrator"] = overlay["orchestrator"]
    config["orchestrator"]["config"] = dict(overlay["orchestrator"]["config"], mode=mode, eval_steps=1)
    path = "prompts/system.md"
    seed = tmp_path / "seed" / path
    seed.parent.mkdir(parents=True)
    original = "Keep native behavior" + MARKER + "[prob-00001] helpful=0 harmful=0 :: Check inputs\n"
    seed.write_text(original, newline="\n")
    config["target"]["include"] = [path]
    config["scope"]["editable"] = [path]
    config["target"]["adapter"] = dict(module=__name__, name="Target")
    config["evaluation"]["benchmark"]["module"] = "tests.system_tests.algorithm.ahe.two_train_tasks"
    config["worker"]["client"] = dict(module=__name__, name="Model")
    return config


class Target(BaseTarget):
    def execute(self, snapshot_id, task, *, timeout):
        directory = Path(self.runtime["directory"])
        text = (
            SnapshotStore(directory, FileRules(lambda _: True, "test"))
            .load(snapshot_id)
            .files["prompts/system.md"]
            .content.decode()
        )
        if task.split == "train":
            score = int("REFLECTION FROM THE PREVIOUS ATTEMPT" in task.public_input["prompt"])
        else:
            score = int("lesson-" not in text)
        with (directory / "target-calls.jsonl").open("a") as stream:
            stream.write(json.dumps(dict(snapshot=snapshot_id, split=task.split, score=score)) + "\n")
        return dict(status="completed", output=score, elapsed=0.01)


class Model(BaseModel):
    async def invoke(self, *, messages):
        previous = self.log.read_text().splitlines() if self.log.exists() else []
        if "[ACE: reflect]" in messages[0]["content"]:
            value = dict(
                reasoning="public feedback",
                error_identification="Missing input checks",
                root_cause_analysis="Strategy omitted a check",
                correct_approach="Check inputs",
                key_insight="Verify assumptions",
                bullet_tags=[dict(id="prob-00001", tag="helpful")],
            )
        else:
            step = 1 + sum("[ACE: curate]" in json.loads(line)[0]["content"] for line in previous)
            value = dict(
                reasoning="new lesson",
                operations=[dict(type="ADD", section="general", content=f"lesson-{step}")],
            )
        with self.log.open("a") as stream:
            stream.write(json.dumps(messages) + "\n")
        return SimpleNamespace(content=json.dumps(value), usage_metadata=Usage(), response_model="offline")
