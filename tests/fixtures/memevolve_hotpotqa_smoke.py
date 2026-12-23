# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Tiny local HotpotQA tournament with deterministic model responses."""

import argparse
import json
from pathlib import Path
from types import SimpleNamespace

import yaml

from corsi.adapters.benchmark.hotpotqa.data import build_local, write_local_dataset
from corsi.algorithm.memevolve.policy import MEMORY, POLICY, retrieve
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore
from tests.support.recipe import make_config
from tests.support.recipe_components import OfflineModel, Usage
from tests.support.recipe_components import Target as BaseTarget

MODULE = "tests.fixtures.memevolve_hotpotqa_smoke"


class Target(BaseTarget):
    def execute(self, snapshot_id, task, *, timeout):
        store = SnapshotStore(Path(self.runtime.get("directory")), FileRules(lambda _: True, "memevolve-smoke"))
        files = store.load(snapshot_id).files
        entries = json.loads(files.get(MEMORY).content)
        policy = json.loads(files.get(POLICY).content)
        retrieved = retrieve("bridge town", entries, policy)
        correct = retrieved == ["bridge town: check both passages"]
        return dict(status="completed", answer="42" if correct else "wrong", output=None, elapsed=0.01,
                    token_usage=dict(complete=True, usage=dict(input_tokens=20, output_tokens=2)))


class Worker(OfflineModel):
    async def invoke(self, *, messages):
        with self.log.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(messages) + "\n")
        inputs = json.loads(messages[1].get("content"))
        if "Distill" in messages[0].get("content"):
            content = json.dumps(["bridge old town", "bridge town: check both passages"])
        else:
            content = json.dumps(dict(ranking="phrase" if inputs.get("slot") == 0 else "overlap", limit=1))
        return SimpleNamespace(content=content, usage_metadata=Usage(), response_model="offline")


def prepare(destination):
    destination.mkdir()
    config = make_config(destination)
    memory = destination / "seed/memory"
    memory.mkdir()
    (destination / "seed" / MEMORY).write_text("[]\n", encoding="utf-8")
    (destination / "seed" / POLICY).write_text('{"ranking":"overlap","limit":2}\n', encoding="utf-8")
    files = {}
    for split, count in (("train", 4), ("val", 1), ("test", 1)):
        path = destination / f"{split}.jsonl"
        with path.open("w", encoding="utf-8") as stream:
            for index in range(count):
                item = f"{split}-{index}"
                print(json.dumps(dict(id=item, question=f"What is the bridge town number for {item}?",
                                      answer="42", context=[[item, ["The number is 42."]]])), file=stream)
        files[split] = path
    manifest, payloads = build_local(files, "hotpot_answer_em_f1", cancelled=lambda: False)
    write_local_dataset(destination / "dataset", manifest, payloads)
    config.get("target").update(include=[MEMORY, POLICY], adapter=dict(module=MODULE, name="Target"))
    config.get("scope").update(editable=[MEMORY, POLICY])
    config.get("worker").update(client=dict(module=MODULE, name="Worker"))
    config.get("loop").update(max_attempts=2)
    config.get("evaluation").update(primary_metric="correct", benchmark=dict(
        module="corsi.adapters.benchmark.hotpotqa.benchmark", name="HotpotQA",
        config=dict(manifest="dataset/manifest.json"),
    ))
    fragment = Path(__file__).resolve().parents[2] / "corsi/algorithm/memevolve/recipe.yaml"
    method = yaml.safe_load(fragment.read_bytes()).get("orchestrator")
    method.get("config").update(batch_size=2, candidates=2, finalists=2, resample=1)
    config.update(name="memevolve-hotpotqa-smoke", orchestrator=method)
    recipe = destination / "recipe.yaml"
    recipe.write_text(yaml.safe_dump(config), encoding="utf-8")
    return recipe


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path)
    print(prepare(parser.parse_args().destination.resolve()))
