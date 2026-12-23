# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Offline components for ADAS (Meta Agent Search) system tests."""

from __future__ import annotations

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
AGENT_CODE = "runtime/agent.py"


def recipe(config, tmp_path, **options):
    overlay = yaml.safe_load((PROJECT / "corsi/algorithm/adas/recipe.yaml").read_text(encoding="utf-8"))
    config["orchestrator"] = overlay["orchestrator"]
    config["orchestrator"]["config"].update(
        {
            "n_generation": 2,
            "reflection_rounds": 2,
            "debug_max": 3,
            "proposal_max_retries": 2,
            "min_valid_score": 0.01,
            "bootstrap_samples": 100,
            "smoke_eval_size": 0,
            "max_val_candidates": 4,
            **options,
        }
    )
    config["loop"].update(max_attempts=12, max_retries=0, stage_timeout=180, total_timeout=900)
    seed_prompt = tmp_path / "seed" / PROMPT
    seed_prompt.parent.mkdir(parents=True)
    seed_prompt.write_text("Initial prompt\n", encoding="utf-8")
    seed_code = tmp_path / "seed" / AGENT_CODE
    seed_code.parent.mkdir(parents=True)
    seed_code.write_text("def solve(q):\n    return 'BASE'\n", encoding="utf-8")
    config["target"]["include"] = [PROMPT, AGENT_CODE]
    config["target"]["adapter"] = dict(module=__name__, name="Target")
    config["evaluation"]["benchmark"].update(module=__name__, name="ScoreBenchmark")
    config["worker"]["client"] = dict(module=__name__, name="Model")
    config["scope"] = dict(editable=[PROMPT, AGENT_CODE], readonly=[], no_access=[])
    return config


class FourTrainBenchmark(BaseBenchmark):
    @classmethod
    def prepare(cls, config, context):
        prepared = super().prepare(config, context)
        for task in prepared["tasks"]:
            if task["split"] == "val":
                task["public_input"] = {"question": "VAL_SENTINEL_NEVER_LEAK"}
            elif task["split"] == "test":
                task["public_input"] = {"question": "TEST_SENTINEL_NEVER_LEAK"}
            else:
                task["public_input"] = {"question": "TRAIN_PUBLIC_EXAMPLE"}
        train = next(task for task in prepared["tasks"] if task["split"] == "train")
        for idx in range(2, 5):
            prepared["tasks"].append(dict(train, task_id=f"train-{idx}", content_id=f"content-train-{idx}"))
        return prepared


class Model(OfflineModel):
    """Proposes progressively stronger code-space agents across generations with 2-round self-reflection."""

    async def invoke(self, *, messages):
        requests = [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []
        with self.log.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(messages) + "\n")
        turn_count = len(messages)
        # Initial propose has 2 messages (system + user); reflect1 has 4; reflect2 has 6.
        propose_count = sum(1 for row in requests if len(row) == 2)
        gen = propose_count + 1 if turn_count == 2 else max(1, propose_count)
        marker = f"GEN_{gen}_FINAL" if turn_count >= 6 else f"GEN_{gen}_DRAFT_{turn_count}"
        payload = {
            "thought": (
                f"**Insights:** Learned from archive before gen {gen}.\n"
                f"**Overall Idea:** Structured verification workflow gen {gen}.\n"
                f"**Implementation:** Update {AGENT_CODE} and {PROMPT} to {marker}."
            ),
            "name": f"Structured Verifier Gen {gen}",
            "operations": [
                {"op": "write", "path": AGENT_CODE, "content": f"def solve(q):\n    return '{marker}'\n"},
                {"op": "write", "path": PROMPT, "content": f"System prompt {marker}\n"},
            ],
        }
        if turn_count > 2:
            payload["reflection"] = f"Self-reflection turn at depth {turn_count} for gen {gen}."
        return SimpleNamespace(content=json.dumps(payload), usage_metadata=Usage(), response_model="offline")


class DebugRecoveryModel(OfflineModel):
    """Gen 1 try-1 gets all-0 accuracy and recovers on debug try-2; Gen 2 try-1 hits no-change and recovers."""

    async def invoke(self, *, messages):
        requests = [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []
        with self.log.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(messages) + "\n")
        last_user = messages[-1]["content"]
        is_debug = "Error during evaluation:" in last_user
        propose_count = sum(1 for row in requests if len(row) == 2)
        gen = propose_count + 1 if len(messages) == 2 else max(1, propose_count)

        if is_debug:
            marker = f"DEBUG_FIXED_GEN_{gen}"
            payload = {
                "debug_thought": f"Fixed error reported: {last_user[:80]}",
                "thought": f"Debugged architecture for gen {gen}",
                "name": f"Recovered Agent Gen {gen}",
                "operations": [
                    {"op": "write", "path": AGENT_CODE, "content": f"def solve(q):\n    return '{marker}'\n"},
                    {"op": "write", "path": PROMPT, "content": f"Prompt {marker}\n"},
                ],
            }
            return SimpleNamespace(content=json.dumps(payload), usage_metadata=Usage(), response_model="offline")

        if gen == 1:
            marker = "ALL_ZERO_BUG"
            ops = [{"op": "write", "path": AGENT_CODE, "content": f"def solve(q):\n    return '{marker}'\n"}]
        else:
            # No-op edits to trigger no_change -> debug reflection
            ops = []
        payload = {
            "thought": f"Initial proposal for gen {gen}",
            "name": f"Candidate Gen {gen}",
            "operations": ops,
        }
        return SimpleNamespace(content=json.dumps(payload), usage_metadata=Usage(), response_model="offline")


class AlwaysZeroModel(OfflineModel):
    """Always proposes an all-zero candidate so debug_max exhausts and discards the generation."""

    async def invoke(self, *, messages):
        with self.log.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(messages) + "\n")
        payload = {
            "thought": "Always broken agent",
            "name": "Broken Agent",
            "debug_thought": "Still broken",
            "operations": [
                {"op": "write", "path": AGENT_CODE, "content": "def solve(q):\n    return 'ALL_ZERO_BUG'\n"}
            ],
        }
        return SimpleNamespace(content=json.dumps(payload), usage_metadata=Usage(), response_model="offline")


class SmokeAndFilterRecoveryModel(OfflineModel):
    """Gen 1 try-1 fails smoke (empty answer) -> recovers; Gen 2 try-1 fails filter (deleted required) -> recovers."""

    async def invoke(self, *, messages):
        requests = [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []
        with self.log.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(messages) + "\n")
        last_user = messages[-1]["content"]
        is_debug = "Error during evaluation:" in last_user
        propose_count = sum(1 for row in requests if len(row) == 2)
        gen = propose_count + 1 if len(messages) == 2 else max(1, propose_count)

        if is_debug:
            marker = f"DEBUG_FIXED_GEN_{gen}"
            payload = {
                "debug_thought": f"Fixed smoke/filter failure: {last_user[:80]}",
                "thought": f"Recovered gen {gen}",
                "name": f"Recovered SmokeFilter Gen {gen}",
                "operations": [
                    {"op": "write", "path": AGENT_CODE, "content": f"def solve(q):\n    return '{marker}'\n"},
                    {"op": "write", "path": PROMPT, "content": f"Prompt {marker}\n"},
                ],
            }
            return SimpleNamespace(content=json.dumps(payload), usage_metadata=Usage(), response_model="offline")

        if gen == 1:
            ops = [{"op": "write", "path": AGENT_CODE, "content": "def solve(q):\n    return 'EMPTY_SMOKE_BUG'\n"}]
        else:
            ops = [{"op": "delete", "path": PROMPT}]
        payload = {
            "thought": f"Initial broken gen {gen}",
            "name": f"SmokeFilter Gen {gen}",
            "operations": ops,
        }
        return SimpleNamespace(content=json.dumps(payload), usage_metadata=Usage(), response_model="offline")


class Target(BaseTarget):
    def execute(self, snapshot_id, task, *, timeout):
        directory = Path(self.runtime["directory"])
        store = SnapshotStore(directory, FileRules(lambda _: True, "adas-test"))
        code_text = store.load(snapshot_id).files[AGENT_CODE].content.decode()
        with (directory / "target-calls.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"snapshot": snapshot_id, "split": task.split, "task_id": task.task_id}) + "\n")
        if "EMPTY_SMOKE_BUG" in code_text:
            return dict(status="completed", output=dict(answer="", score=0.0), elapsed=0.01)
        if "ALL_ZERO_BUG" in code_text:
            return dict(status="completed", output=dict(answer="wrong", score=0.0), elapsed=0.01)
        if "GEN_2_FINAL" in code_text:
            score = 0.95
        elif "DEBUG_FIXED_GEN_2" in code_text:
            score = 0.90
        elif "DEBUG_FIXED_GEN_1" in code_text:
            score = 0.75
        elif "GEN_1_FINAL" in code_text:
            score = 0.70
        else:
            score = 0.25
        return dict(status="completed", output=dict(answer=f"ans:{score}", score=score), elapsed=0.01)


class ScoreBenchmark(FourTrainBenchmark):
    def grade(self, task, output, *, timeout):
        payload = output["payload"]
        score = float(payload["score"]) if isinstance(payload, dict) else float(payload)
        return dict(scores={"score": score}, artifacts=[])
