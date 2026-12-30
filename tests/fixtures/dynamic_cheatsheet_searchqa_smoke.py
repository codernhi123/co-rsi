# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Prepare deterministic offline Dynamic Cheatsheet SearchQA Recipes for smoke and system tests."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from types import SimpleNamespace

import yaml

from corsi.algorithm.dynamic_cheatsheet.operators.optimize.curator import SHEET
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore
from tests.fixtures.hgm_searchqa_smoke import prepare as prepare_searchqa
from tests.support.recipe_components import OfflineModel, Usage
from tests.support.recipe_components import Target as BaseTarget


class Target(BaseTarget):
    def execute(self, snapshot_id, task, *, timeout):
        directory = Path(self.runtime["directory"])
        store = SnapshotStore(directory, FileRules(lambda _: True, "dc-smoke"))
        files = store.load(snapshot_id).files
        target_path = SHEET if SHEET in files else "prompts/system.md"
        sheet = files[target_path].content.decode("utf-8")
        with (directory / "dc-target.jsonl").open("a", encoding="utf-8") as stream:
            print(json.dumps(dict(task=task.task_id, split=task.split, sheet=sheet)), file=stream)
        answer = "42" if "Read the context" in sheet and "Corrupt guidance" not in sheet else "unknown"
        return dict(status="completed", answer=answer, output=dict(answer=answer), elapsed=0.0)


class Worker(OfflineModel):
    async def invoke(self, *, messages):
        with self.log.open("a", encoding="utf-8") as stream:
            print(json.dumps(messages), file=stream)
        user = messages[-1]["content"]
        if "Read the context." in user.split("## CURRENT INPUT")[0]:
            content = "malformed without tags"
        else:
            content = "NEW CHEATSHEET:\n<cheatsheet>Read the context.</cheatsheet>"
        return SimpleNamespace(content=content, usage_metadata=Usage(), response_model="offline")


class InlineValSelectWorker(OfflineModel):
    """Step 0 improves cheatsheet (Read the context.); Step 1 degrades it (Corrupt guidance)."""

    async def invoke(self, *, messages):
        idx = 0
        if self.log.exists():
            idx = len(self.log.read_text(encoding="utf-8").splitlines())
        with self.log.open("a", encoding="utf-8") as stream:
            print(json.dumps(messages), file=stream)
        if idx == 0:
            content = "NEW CHEATSHEET:\n<cheatsheet>Version: 1\nRead the context.</cheatsheet>"
        else:
            content = "NEW CHEATSHEET:\n<cheatsheet>Version: 2\nCorrupt guidance.</cheatsheet>"
        return SimpleNamespace(content=content, usage_metadata=Usage(), response_model="offline")


class RetryAndMultiRoundWorker(OfflineModel):
    """First call omits tags (triggers retry), retry succeeds; round 2 refines with prior answers."""

    async def invoke(self, *, messages):
        with self.log.open("a", encoding="utf-8") as stream:
            print(json.dumps(messages), file=stream)
        user = messages[-1]["content"]
        if "FORMAT RETRY NOTICE" not in user and "PRIOR REFINEMENT ROUND ANSWERS" not in user:
            content = "Oops forgot tags."
        elif "PRIOR REFINEMENT ROUND ANSWERS" in user:
            content = "<cheatsheet>Version: 2\nRead the context and double-check.</cheatsheet>"
        else:
            content = "<cheatsheet>Version: 1\nRead the context.</cheatsheet>"
        return SimpleNamespace(content=content, usage_metadata=Usage(), response_model="offline")


class EmptyOutputTarget(Target):
    def execute(self, snapshot_id, task, *, timeout):
        result = super().execute(snapshot_id, task, timeout=timeout)
        if task.split == "train":
            result.update(answer="", output={})
        return result


def prepare(
    destination,
    *,
    target_path=SHEET,
    initial_content="Answer briefly.\n",
    worker_name="Worker",
    config_overrides=None,
    max_attempts=2,
):
    recipe = prepare_searchqa(destination)
    config = yaml.safe_load(recipe.read_bytes())
    sheet = destination / "seed" / target_path
    sheet.parent.mkdir(parents=True, exist_ok=True)
    sheet.write_text(initial_content, encoding="utf-8")
    config["target"].update(include=[target_path], adapter=dict(module=__spec__.name, name="Target"))
    config["scope"].update(editable=[target_path])
    config["worker"].update(client=dict(module=__spec__.name, name=worker_name))
    config["loop"]["max_attempts"] = max_attempts
    fragment = Path(__file__).resolve().parents[2] / "corsi/algorithm/dynamic_cheatsheet/recipe.yaml"
    method = yaml.safe_load(fragment.read_bytes())["orchestrator"]
    method["config"]["max_parse_retries"] = 0
    if config_overrides:
        method["config"].update(config_overrides)
    config.update(name="dynamic-cheatsheet-searchqa-smoke", orchestrator=method)
    recipe.write_text(yaml.safe_dump(config), encoding="utf-8")
    return recipe


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path)
    print(prepare(parser.parse_args().destination.resolve()))
