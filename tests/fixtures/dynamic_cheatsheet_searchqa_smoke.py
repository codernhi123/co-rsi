# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Prepare a deterministic two-step SearchQA cheatsheet stream."""

import argparse
import json
from pathlib import Path
from types import SimpleNamespace

import yaml

from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore
from library.algorithms.dynamic_cheatsheet.operators.optimize.curator import SHEET
from tests.fixtures.hgm_searchqa_smoke import prepare as prepare_searchqa
from tests.support.recipe_components import OfflineModel, Usage
from tests.support.recipe_components import Target as BaseTarget


class Target(BaseTarget):
    def execute(self, snapshot_id, task, *, timeout):
        directory = Path(self.runtime["directory"])
        store = SnapshotStore(directory, FileRules(lambda _: True, "dc-smoke"))
        sheet = store.load(snapshot_id).files[SHEET].content.decode()
        with (directory / "dc-target.jsonl").open("a", encoding="utf-8") as stream:
            print(json.dumps(dict(task=task.task_id, split=task.split, sheet=sheet)), file=stream)
        answer = "42" if "Read the context" in sheet else "unknown"
        return dict(status="completed", answer=answer, output=dict(answer=answer), elapsed=0.0)


class Worker(OfflineModel):
    async def invoke(self, *, messages):
        with self.log.open("a", encoding="utf-8") as stream:
            print(json.dumps(messages), file=stream)
        previous = json.loads(messages[1]["content"])["previous"]
        content = "malformed" if previous == "Read the context." else "<cheatsheet>Read the context.</cheatsheet>"
        return SimpleNamespace(content=content, usage_metadata=Usage(), response_model="offline")


class EmptyOutputTarget(Target):
    def execute(self, snapshot_id, task, *, timeout):
        result = super().execute(snapshot_id, task, timeout=timeout)
        if task.split == "train":
            result.update(answer="", output={})
        return result


def prepare(destination):
    recipe = prepare_searchqa(destination)
    config = yaml.safe_load(recipe.read_bytes())
    sheet = destination / "seed" / SHEET
    sheet.parent.mkdir()
    sheet.write_text("Answer briefly.\n", encoding="utf-8")
    config["target"].update(include=[SHEET], adapter=dict(module=__spec__.name, name="Target"))
    config["scope"].update(editable=[SHEET])
    config["worker"].update(client=dict(module=__spec__.name, name="Worker"))
    config["loop"]["max_attempts"] = 2
    fragment = Path(__file__).resolve().parents[2] / "library/algorithms/dynamic_cheatsheet/recipe.yaml"
    method = yaml.safe_load(fragment.read_bytes())["orchestrator"]
    config.update(name="dynamic-cheatsheet-searchqa-smoke", orchestrator=method)
    recipe.write_text(yaml.safe_dump(config), encoding="utf-8")
    return recipe


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path)
    print(prepare(parser.parse_args().destination.resolve()))
