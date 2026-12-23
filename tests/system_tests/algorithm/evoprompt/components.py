# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Offline test components for EvoPrompt runtime system tests."""

from __future__ import annotations

import copy
import json
import re
from pathlib import Path
from types import SimpleNamespace

import yaml

from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore
from tests.support.paths import PROJECT
from tests.support.recipe_components import Benchmark as BaseBenchmark
from tests.support.recipe_components import OfflineModel, Usage
from tests.support.recipe_components import Target as BaseTarget

SEED_PROMPT = "prompts/system.md"
_QUALITY_RE = re.compile(r"QUALITY=(\d+(?:\.\d+)?)")
_VAL_RE = re.compile(r"VAL=(\d+(?:\.\d+)?)")


def recipe(config, tmp_path, **options):
    config = copy.deepcopy(config)
    overlay = yaml.safe_load((PROJECT / "corsi/algorithm/evoprompt/recipe.yaml").read_text(encoding="utf-8"))
    config["orchestrator"] = overlay["orchestrator"]
    config["orchestrator"]["config"].update(
        {
            "evo_mode": "de",
            "popsize": 4,
            "budget": 2,
            "sel_mode": "wheel",
            "ga_mode": "topk",
            "template": "v1",
            "donor_random": False,
            "demo_domain": "auto",
            "initial_mode": "para_topk",
            "initial_prompts": [],
            "max_workers": 1,
            "max_generation_retries": 1,
            "max_val_candidates": 3,
            "deduplicate_population": True,
            **options,
        }
    )
    config["loop"].update(max_attempts=40, max_retries=0)
    seed = tmp_path / "seed" / SEED_PROMPT
    seed.parent.mkdir(parents=True, exist_ok=True)
    seed.write_text("Seed prompt QUALITY=10 VAL=10", encoding="utf-8")
    config["target"]["include"] = [SEED_PROMPT]
    config["target"]["adapter"] = dict(module=__name__, name="PromptScoreTarget")
    config["worker"]["client"] = dict(module=__name__, name="EvoPromptOfflineModel")
    config["evaluation"]["benchmark"].update(module=__name__, name="MultiSplitBenchmark")
    config["scope"] = dict(editable=[SEED_PROMPT], readonly=[], no_access=[])
    return config


class EvoPromptOfflineModel(OfflineModel):
    """Deterministic offline Worker model responding to paraphrase, DE, and GA prompts."""

    async def invoke(self, *, messages):
        idx = 0
        if self.log.exists():
            idx = len(self.log.read_text(encoding="utf-8").splitlines())
        with self.log.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(messages) + "\n")
        content = messages[-1]["content"]

        if "Generate a variation of the following instruction" in content:
            score = 20 + idx * 5
            reply = f"Paraphrased prompt #{idx} QUALITY={score} VAL={score}"
        elif "Identify the different parts between the Prompt 1 and Prompt 2:" in content:
            score = 50 + idx * 5
            val_score = score - 2 if idx % 3 == 0 else score + 3
            reply = (
                "1. Identifying different parts...\n"
                "2. Mutating different parts...\n"
                "3. Combining...\n"
                f"4. Final Prompt: <prompt>DE evolved prompt #{idx} QUALITY={score} VAL={val_score}</prompt>"
            )
        elif "Randomly mutate Prompt 1 and Prompt 2" in content:
            score = 60 + idx * 4
            reply = f"3. Crossover Final Prompt: <prompt>DE-v3 prompt #{idx} QUALITY={score} VAL={score}</prompt>"
        elif "Crossover the following prompts" in content:
            score = 55 + idx * 5
            reply = (
                "1. Crossover Prompt: Combined.\n"
                f"2. <prompt>GA evolved prompt #{idx} QUALITY={score} VAL={score}</prompt>"
            )
        else:
            reply = f"<prompt>Fallback prompt #{idx} QUALITY=15 VAL=15</prompt>"

        return SimpleNamespace(content=reply, usage_metadata=Usage(), response_model="offline")


class DuplicateAndNoChangeModel(OfflineModel):
    """Emits duplicates and identical prompt text to verify ResourceGuard dedup and no_change."""

    async def invoke(self, *, messages):
        idx = 0
        if self.log.exists():
            idx = len(self.log.read_text(encoding="utf-8").splitlines())
        with self.log.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(messages) + "\n")
        content = messages[-1]["content"]
        if "Generate a variation" in content:
            if idx == 0:
                reply = "Unique init QUALITY=30 VAL=30"
            elif idx == 1:
                # Exact duplicate of idx 0 -> should trigger duplicate_instruction without re-evaluating
                reply = "Unique init QUALITY=30 VAL=30"
            else:
                # Exact match to root -> triggers no_change
                reply = "Seed prompt QUALITY=10 VAL=10"
        else:
            # During evolution, reproduce existing prompt -> deduplicated
            reply = "<prompt>Unique init QUALITY=30 VAL=30</prompt>"
        return SimpleNamespace(content=reply, usage_metadata=Usage(), response_model="offline")


class RejectedDuplicateModel(OfflineModel):
    """Generates a candidate rejected in slot 0, then regenerates it in a later slot."""

    async def invoke(self, *, messages):
        idx = 0
        if self.log.exists():
            idx = len(self.log.read_text(encoding="utf-8").splitlines())
        with self.log.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(messages) + "\n")
        content = messages[-1]["content"]
        if "Generate a variation" in content:
            scores = (80, 15, 25)
            score = scores[idx % len(scores)]
            reply = f"Init slot #{idx} QUALITY={score} VAL={score}"
        elif idx == 3:
            # Gen 0 slot 0 (root=10) gets replaced by 90; next slot gets a losing candidate.
            reply = "<prompt>Winner prompt QUALITY=90 VAL=90</prompt>"
        elif idx == 4:
            # Slot 1 has incumbent 80 -> 45 loses and becomes rejected_gate!
            reply = "<prompt>Mid candidate QUALITY=45 VAL=45</prompt>"
        else:
            # Later slot (incumbent 15 or 25) regenerates Mid candidate (45) -> beats 15/25!
            reply = "<prompt>Mid candidate QUALITY=45 VAL=45</prompt>"
        return SimpleNamespace(content=reply, usage_metadata=Usage(), response_model="offline")


class PromptScoreTarget(BaseTarget):
    """Scores each snapshot purely from the prompt file's QUALITY (train) and VAL (val) markers."""

    def execute(self, snapshot_id, task, *, timeout):
        directory = Path(self.runtime["directory"])
        store = SnapshotStore(directory, FileRules(lambda _: True, "evoprompt-test"))
        files = store.load(snapshot_id).files
        prompt = files[SEED_PROMPT].content.decode("utf-8")
        pattern = _VAL_RE if task.split == "val" else _QUALITY_RE
        match = pattern.search(prompt)
        score = float(match.group(1)) if match else 0.0
        with (directory / "target-calls.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(
                json.dumps(
                    {
                        "snapshot": snapshot_id,
                        "split": task.split,
                        "task_id": task.task_id,
                        "score": score,
                    }
                )
                + "\n"
            )
        return {"status": "completed", "output": score, "elapsed": 0.01}


class MultiSplitBenchmark(BaseBenchmark):
    """Provides 2 Train, 2 Val, and 1 Sealed Test task for deterministic offline testing."""

    @classmethod
    def prepare(cls, config, context):
        prepared = super().prepare(config, context)
        train = next(task for task in prepared["tasks"] if task["split"] == "train")
        val = next(task for task in prepared["tasks"] if task["split"] == "val")
        prepared["tasks"].append(dict(train, task_id="train-2", content_id="content-train-2"))
        prepared["tasks"].append(dict(val, task_id="val-2", content_id="content-val-2"))
        return prepared


class MinimizeScoreBenchmark(MultiSplitBenchmark):
    """Benchmark whose primary metric direction is minimize (lower score is better)."""

    metrics = {"score": dict(unit="count", direction="minimize", aggregation="mean", zero_is_failure=False)}
    failure_scores = {"score": 100.0}
