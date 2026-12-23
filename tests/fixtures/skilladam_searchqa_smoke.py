# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Prepare a tiny offline SkillAdam SearchQA Recipe."""

import argparse
import json
import shutil
from pathlib import Path
from types import SimpleNamespace

import yaml

from corsi.adapters.benchmark.searchqa.data import PREFIX, SEPARATOR, build_local, write_local_dataset
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore
from tests.fixtures.hgm_searchqa_smoke import prepare as prepare_searchqa
from tests.support.recipe_components import OfflineModel, Usage
from tests.support.recipe_components import Target as BaseTarget

SKILL = "skills/searchqa/SKILL.md"


class Target(BaseTarget):
    def execute(self, snapshot_id, task, *, timeout):
        store = SnapshotStore(Path(self.runtime.get("directory")), FileRules(lambda _: True, "skilladam-smoke"))
        content = store.load(snapshot_id).files.get(SKILL).content
        answer = "42" if b"Read the context" in content or task.task_id == "train-0" else "incorrect"
        return dict(status="completed", answer=answer, output=None, elapsed=0.0)


class Worker(OfflineModel):
    async def invoke(self, *, messages):
        with self.log.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(messages) + "\n")
        if "unified diff" in messages[0].get("content", ""):
            inputs = json.loads(messages[1]["content"])
            batch = {item["task_id"] for item in inputs["train"]}
            if "train-0" in batch:
                content = self._patch("Answer briefly.", "Read the context.")
            elif "train-2" in batch:
                content = self._patch("Read the context.", "Ignore the context.")
            else:
                content = "invalid patch"
        else:
            content = '[{"label":"context","status":"resolved","approach":"Read supplied context"}]'
        return SimpleNamespace(content=content, usage_metadata=Usage(), response_model="offline")

    @staticmethod
    def _patch(before, after):
        return f"--- a/{SKILL}\n+++ b/{SKILL}\n@@ -1 +1 @@\n-{before}\n+{after}"


def prepare(destination, *, rounds=1):
    recipe = prepare_searchqa(destination)
    config = yaml.safe_load(recipe.read_text(encoding="utf-8"))
    if rounds > 1:
        _batch_data(destination, rounds)
        config["evaluation"]["benchmark"]["config"]["manifest"] = "batch-dataset/manifest.json"
    skill = destination / "seed" / SKILL
    skill.parent.mkdir(parents=True)
    skill.write_bytes(b"Answer briefly.\n")
    config.get("target").update(include=[SKILL], adapter=dict(module=__spec__.name, name="Target"))
    config.get("scope").update(editable=[SKILL])
    config.get("worker").update(client=dict(module=__spec__.name, name="Worker"))
    fragment = Path(__file__).resolve().parents[2] / "corsi/algorithm/skilladam/recipe.yaml"
    method = yaml.safe_load(fragment.read_text(encoding="utf-8")).get("orchestrator")
    method["config"].update(batch_size=2, min_iterations=1, max_iterations=rounds, patch_attempts=2)
    config["loop"]["max_attempts"] = rounds
    config.update(name="skilladam-searchqa-smoke", orchestrator=method)
    recipe.write_text(yaml.safe_dump(config), encoding="utf-8")
    return recipe


def _batch_data(destination, rounds):
    project = Path(__file__).resolve().parents[2]
    fixtures = project / "tests/fixtures/experiment-composition/datasets/local/searchqa"
    task_file = destination / "train-source.jsonl"
    shutil.copyfile(fixtures / "train.jsonl", task_file)
    with task_file.open("a", encoding="utf-8") as stream:
        for index in range(2, rounds * 2):
            prompt = f"{PREFIX}The number is 42.{SEPARATOR}What is the number in example {index}?"
            print(json.dumps(dict(id=f"train-{index}", input=prompt, answers=["42"])),
                  file=stream)
    sources = dict(train=task_file, val=fixtures / "val.jsonl", test=fixtures / "test.jsonl")
    manifest, payload = build_local(sources, "text_em_f1", cancelled=lambda: False)
    write_local_dataset(destination / "batch-dataset", manifest, payload)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path)
    parser.add_argument("--rounds", type=int, choices=(1, 3), default=1)
    args = parser.parse_args()
    print(prepare(args.destination.resolve(), rounds=args.rounds))
