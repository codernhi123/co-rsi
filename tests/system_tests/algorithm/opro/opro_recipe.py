# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Offline OPRO recipe used to score and resume complete Scope texts."""

import json
from pathlib import Path
from types import SimpleNamespace

import yaml

from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore
from tests.support.paths import PROJECT
from tests.support.recipe_components import Benchmark as BaseBenchmark
from tests.support.recipe_components import OfflineModel, Usage
from tests.support.recipe_components import Target as BaseTarget

PROMPT = "prompts/system.md"
GUIDE = "notes/guide.txt"
PROPOSALS = (
    ("Weaker", "Guide"),
    ("Weaker", "Guide"),
    ("Winner", "New guide"),
    ("Equal winner", "A different guide"),
    ("Winner", "New guide"),
    ("Another weak", "Guide"),
)


def opro_recipe(config, tmp_path):
    overlay = yaml.safe_load((PROJECT / "corsi/algorithm/opro/recipe.yaml").read_text())
    config["orchestrator"] = overlay["orchestrator"]
    config["orchestrator"]["config"]["candidate_count"] = 3
    config["loop"].update(overlay["loop"], max_attempts=2)
    for path, text in ((PROMPT, "Initial"), (GUIDE, "Guide")):
        seed = tmp_path / "seed" / path
        seed.parent.mkdir(parents=True, exist_ok=True)
        seed.write_text(text)
    config["target"]["include"] = [PROMPT, GUIDE]
    config["scope"]["editable"] = ["prompts/*.md", GUIDE]
    config["target"]["adapter"] = dict(module=__name__, name="Target")
    config["worker"]["client"] = dict(module=__name__, name="Model")
    config["evaluation"]["benchmark"].update(module=__name__, name="Benchmark")
    return config


class Model(OfflineModel):
    @classmethod
    def normalize_config(cls, config, *, base_dir):
        config = dict(config)
        proposal_start = config.pop("proposal_start", 0)
        return dict(super().normalize_config(config, base_dir=base_dir), proposal_start=proposal_start)

    def __init__(self, log, proposal_start=0):
        super().__init__(log)
        self.proposal_start = proposal_start

    async def invoke(self, *, messages):
        index = len(self.log.read_text().splitlines()) if self.log.exists() else 0
        prompt, guide = PROPOSALS[self.proposal_start + index]
        with self.log.open("a") as stream:
            stream.write(json.dumps(messages) + "\n")
        return SimpleNamespace(
            content=json.dumps({PROMPT: prompt, GUIDE: guide}),
            usage_metadata=Usage(),
            response_model="offline",
        )


class Target(BaseTarget):
    def execute(self, snapshot_id, task, *, timeout):
        directory = Path(self.runtime["directory"])
        store = SnapshotStore(directory, FileRules(lambda _: True, "opro-test"))
        files = store.load(snapshot_id).files
        collection = (files[PROMPT].content.decode(), files[GUIDE].content.decode())
        score = {
            ("Initial", "Guide"): 0.5,
            ("Winner", "New guide"): 1,
            ("Equal winner", "A different guide"): 1,
        }.get(collection, 0)
        with (directory / "target-calls.jsonl").open("a") as stream:
            stream.write(json.dumps(dict(snapshot=snapshot_id, split=task.split)) + "\n")
        return dict(status="completed", output=score, elapsed=0.01)


class Benchmark(BaseBenchmark):
    @classmethod
    def prepare(cls, config, context):
        prepared = super().prepare(config, context)
        prepared["tasks"] = [task for task in prepared["tasks"] if task["split"] != "val"]
        return prepared
