"""Offline test components for Evo-Harness runtime system tests."""

import json
from pathlib import Path
from types import SimpleNamespace

import yaml

from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore
from tests.support.paths import PROJECT
from tests.support.recipe_components import Benchmark as BaseBenchmark
from tests.support.recipe_components import OfflineModel, Usage
from tests.support.recipe_components import Target as BaseTarget

SEED_SKILL = "skills/base-guide/SKILL.md"


def recipe(config, tmp_path, *, max_attempts=4, **options):
    overlay = yaml.safe_load((PROJECT / "corsi/algorithm/evo_harness/recipe.yaml").read_text())
    config["orchestrator"] = overlay["orchestrator"]
    config["orchestrator"]["config"].update(
        {
            "mode": "offline",
            "num_epochs": 1,
            "batch_size": 2,
            "eval_steps": 1,
            "shuffle": False,
            "min_general_failures": 2,
            **options,
        }
    )
    config["loop"].update(max_attempts=max_attempts, max_retries=0, run_seed=42)
    seed = tmp_path / "seed" / SEED_SKILL
    seed.parent.mkdir(parents=True)
    seed.write_text(
        "---\nname: base-guide\ndescription: Initial seed skill.\n---\n\n- Start carefully.\n",
        encoding="utf-8",
    )
    config["target"]["include"] = ["skills/**"]
    config["target"]["adapter"] = dict(module=__name__, name="Target")
    config["worker"]["client"] = dict(module=__name__, name="Model")
    config["evaluation"]["benchmark"].update(module=__name__, name="MultiTrainBenchmark")
    config["scope"] = dict(editable=["skills/**"], readonly=[], no_access=[])
    return config


class Model(OfflineModel):
    async def invoke(self, *, messages):
        with self.log.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(messages) + "\n")
        system_text = messages[0]["content"]
        user_text = messages[1]["content"]

        if "Step 2: Propose a GENERALIZABLE skill" in user_text:
            if "You PASSED this task" in user_text:
                reply = (
                    "PATTERN: Reusable verification\n"
                    "TECHNIQUE: Check output format\n"
                    "TOPIC: formatting\n"
                    "ACTION: NEW\n"
                    "NAME: pass-check\n"
                    "DESCRIPTION: Verify output formatting before returning.\n"
                    "CONTENT:\n"
                    "## When to use\n- Formatting tasks\n"
                    "## Key techniques\n- Confirm exact output format.\n"
                )
            else:
                reply = (
                    "ISSUE: Missed exact verification step\n"
                    "DETAIL: Agent did not check final state\n"
                    "TOPIC: verification\n"
                    "ACTION: NEW\n"
                    "NAME: check-final-state\n"
                    "DESCRIPTION: Use when tasks require verifying final state.\n"
                    "CONTENT:\n"
                    "## When to use\n- Stateful tasks\n"
                    "## Key techniques\n- Always verify final state before finishing.\n"
                )
        elif "You are a skill curator for a task-solving agent" in system_text:
            if "check-final-state" in system_text and "Current Skill Library (0/" in system_text:
                reply = "ACCEPT: check-final-state"
            elif "pass-check" in system_text and "Current Skill Library (0/" in system_text:
                reply = "ACCEPT: pass-check"
            else:
                reply = (
                    "MERGE: check-final-state INTO check-final-state\n"
                    "NEW_CONTENT:\n"
                    "## When to use\n- Stateful tasks\n"
                    "## Key techniques\n- Verify final state and re-check edge cases.\n"
                )
        elif "You are a meta-learning curator" in system_text:
            if "Current General Skills (0/" in system_text:
                reply = (
                    "NEW_GENERAL: verify-before-submit\n"
                    "DESCRIPTION: Always verify constraints before final submission.\n"
                    "CONTENT:\n"
                    "## When to use\n- Any multi-step task\n"
                    "## Strategy\n- Re-read constraints and verify output before submitting.\n"
                )
            else:
                reply = "NO_PATTERNS"
        else:
            reply = "ACTION: NONE"

        return SimpleNamespace(content=reply, usage_metadata=Usage(), response_model="offline")


class NoChangeModel(OfflineModel):
    async def invoke(self, *, messages):
        with self.log.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(messages) + "\n")
        return SimpleNamespace(content="ACTION: NONE", usage_metadata=Usage(), response_model="offline")


class Target(BaseTarget):
    def execute(self, snapshot_id, task, *, timeout):
        directory = Path(self.runtime["directory"])
        store = SnapshotStore(directory, FileRules(lambda _: True, "evo-harness-test"))
        files = store.load(snapshot_id).files
        has_topic = any(path.startswith("skills/topic--") for path in files)
        has_general = any(path.startswith("skills/general--") for path in files)
        if has_topic and has_general:
            score = 1.0
        elif has_topic or has_general:
            score = 0.6
        else:
            score = 0.0
        with (directory / "target-calls.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"snapshot": snapshot_id, "split": task.split, "task_id": task.task_id}) + "\n")
        return {"status": "completed", "output": score, "elapsed": 0.01}


class MultiTrainBenchmark(BaseBenchmark):
    @classmethod
    def prepare(cls, config, context):
        prepared = super().prepare(config, context)
        train = next(task for task in prepared["tasks"] if task["split"] == "train")
        prepared["tasks"].append(dict(train, task_id="train-2"))
        prepared["tasks"].append(dict(train, task_id="train-3"))
        prepared["tasks"].append(dict(train, task_id="train-4"))
        return prepared
