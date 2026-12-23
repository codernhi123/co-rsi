"""Offline models score the actual candidate Skill and expose Worker requests."""

import json
from pathlib import Path
from types import SimpleNamespace

import yaml

from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore
from tests.support.paths import PROJECT
from tests.support.recipe_components import Benchmark as BaseBenchmark
from tests.support.recipe_components import OfflineModel, Usage
from tests.support.recipe_components import Target as BaseTarget

SKILL = "skills/main.md"


def recipe(config, tmp_path, **options):
    overlay = yaml.safe_load((PROJECT / "corsi/algorithm/skillopt/recipe.yaml").read_text())
    config["orchestrator"] = overlay["orchestrator"]
    max_steps = options.pop("max_steps", 3)
    config["orchestrator"]["config"].update(
        {"num_epochs": 3, "batch_size": 1, "slow_update_gate_with_selection": True, **options}
    )
    config["loop"].update(max_attempts=max_steps, max_retries=0)
    seed = tmp_path / "seed" / SKILL
    seed.parent.mkdir(parents=True)
    seed.write_text("Initial\n", encoding="utf-8")
    config["target"]["include"] = [SKILL]
    config["target"]["adapter"] = dict(module=__name__, name="Target")
    config["worker"]["client"] = dict(module=__name__, name="Model")
    config["scope"] = dict(editable=["skills/**"], readonly=[], no_access=[])
    return config


class Model(OfflineModel):
    async def invoke(self, *, messages):
        requests = [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []
        with self.log.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(messages) + "\n")
        instruction = messages[0]["content"]
        if "meta_skill_content" in instruction:
            reply = dict(meta_skill_content="Preserve verified improvements.")
        elif '"guidance"' in instruction:
            reply = dict(guidance={SKILL: "Keep long-term guidance."})
        else:
            fast = sum("single minibatch" in row[0]["content"] for row in requests)
            content = ["Winner", "Tie", "Later"][min(fast, 2)]
            reply = dict(edits=[dict(op="append", path=SKILL, content=content, target="")])
        return SimpleNamespace(content=json.dumps(reply), usage_metadata=Usage(), response_model="offline")


class Target(BaseTarget):
    def execute(self, snapshot_id, task, *, timeout):
        directory = Path(self.runtime["directory"])
        store = SnapshotStore(directory, FileRules(lambda _: True, "skillopt-test"))
        text = store.load(snapshot_id).files[SKILL].content.decode()
        score = 0.25 if "Winner" not in text else 1 if "SLOW_UPDATE_START" in text else 0.5
        with (directory / "target-calls.jsonl").open("a") as stream:
            stream.write(json.dumps(dict(snapshot=snapshot_id, split=task.split)) + "\n")
        return dict(status="completed", output=score, elapsed=0.01)


class TwoTrainBenchmark(BaseBenchmark):
    @classmethod
    def prepare(cls, config, context):
        prepared = super().prepare(config, context)
        train = next(task for task in prepared["tasks"] if task["split"] == "train")
        prepared["tasks"].append(dict(train, task_id="train-second"))
        return prepared


class RegressiveSlowTarget(Target):
    def execute(self, snapshot_id, task, *, timeout):
        result = super().execute(snapshot_id, task, timeout=timeout)
        store = SnapshotStore(Path(self.runtime["directory"]), FileRules(lambda _: True, "skillopt-test"))
        if b"SLOW_UPDATE_START" in store.load(snapshot_id).files[SKILL].content:
            result["output"] = 0.1
        return result
