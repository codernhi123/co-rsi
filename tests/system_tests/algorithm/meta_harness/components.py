# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Offline components for Meta-Harness system tests."""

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


def recipe(config, tmp_path, **options):
    overlay = yaml.safe_load((PROJECT / "corsi/algorithm/meta_harness/recipe.yaml").read_text())
    config["orchestrator"] = overlay["orchestrator"]
    max_iterations = options.pop("max_iterations", 2)
    run_seed = options.pop("seed", 42)
    config["orchestrator"]["config"].update(
        {
            "candidates_per_iteration": 2,
            "max_workers": 1,
            "parent_selection": "best_frontier",
            "pareto_mode": "accuracy_cost",
            "proposer_info_mode": "full",
            "smoke_eval_size": 0,
            **options,
        }
    )
    config["loop"].update(
        max_attempts=max_iterations,
        run_seed=run_seed,
        max_retries=0,
        stage_timeout=180,
        total_timeout=900,
    )
    seed = tmp_path / "seed" / PROMPT
    seed.parent.mkdir(parents=True)
    seed.write_text("Initial prompt\n", encoding="utf-8")
    config["target"]["include"] = [PROMPT]
    config["target"]["adapter"] = dict(module=__name__, name="Target")
    config["evaluation"]["benchmark"].update(module=__name__, name="ScoreBenchmark")
    config["worker"]["client"] = dict(module=__name__, name="Model")
    config["scope"] = dict(editable=[PROMPT], readonly=[], no_access=[])
    return config


class FourTrainBenchmark(BaseBenchmark):
    @classmethod
    def prepare(cls, config, context):
        prepared = super().prepare(config, context)
        train = next(task for task in prepared["tasks"] if task["split"] == "train")
        for idx in range(2, 5):
            prepared["tasks"].append(dict(train, task_id=f"train-{idx}", content_id=f"content-train-{idx}"))
        return prepared


class Model(OfflineModel):
    async def invoke(self, *, messages):
        requests = [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []
        with self.log.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(messages) + "\n")
        system = messages[0]["content"]
        if "Meta-Harness Proposer" in system:
            diag_idx = sum("Meta-Harness Proposer" in row[0]["content"] for row in requests)
            reply = json.dumps(
                dict(
                    hypothesis=f"Hypothesis #{diag_idx + 1}: improve reasoning structure",
                    axis="exploitation" if diag_idx % 2 == 0 else "exploration",
                    mechanism_axis="prompt_architecture",
                    base_candidate="baseline_root",
                    failure_evidence=["Train tasks scored below optimal"],
                    components=[f"mech_{diag_idx + 1}"],
                    post_eval_takeaway="Structured reasoning improves accuracy.",
                    changes=f"Write candidate v{diag_idx + 1}",
                    plan=f"Update prompts/system.md to IMPROVED_V{diag_idx + 1}.",
                )
            )
            return SimpleNamespace(content=f"```json\n{reply}\n```", usage_metadata=Usage(), response_model="offline")
        # Optimize call (direct_llm_patch)
        opt_idx = sum("Meta-Harness Proposer" not in row[0]["content"] for row in requests)
        marker = f"IMPROVED_V{opt_idx + 1}"
        patch = json.dumps(
            dict(
                operations=[
                    dict(
                        op="write",
                        path=PROMPT,
                        content=f"Improved prompt {marker}\n",
                    )
                ]
            )
        )
        return SimpleNamespace(content=patch, usage_metadata=Usage(), response_model="offline")


class EmptyFirstModel(OfflineModel):
    """Emits an empty-output marker on first candidate so smoke test rejects it."""

    async def invoke(self, *, messages):
        requests = [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []
        with self.log.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(messages) + "\n")
        system = messages[0]["content"]
        if "Meta-Harness Proposer" in system:
            reply = json.dumps(
                dict(
                    hypothesis="Test smoke filter",
                    axis="exploration",
                    mechanism_axis="general",
                    base_candidate="baseline_root",
                    failure_evidence=["smoke check"],
                    components=["smoke"],
                    post_eval_takeaway="check",
                    changes="update",
                    plan="update prompts/system.md",
                )
            )
            return SimpleNamespace(content=reply, usage_metadata=Usage(), response_model="offline")
        opt_idx = sum("Meta-Harness Proposer" not in row[0]["content"] for row in requests)
        marker = "EMPTY_OUT" if opt_idx == 0 else "IMPROVED_V2"
        patch = json.dumps(
            dict(operations=[dict(op="write", path=PROMPT, content=f"Prompt {marker}\n")])
        )
        return SimpleNamespace(content=patch, usage_metadata=Usage(), response_model="offline")


class Target(BaseTarget):
    def execute(self, snapshot_id, task, *, timeout):
        directory = Path(self.runtime["directory"])
        store = SnapshotStore(directory, FileRules(lambda _: True, "mh-test"))
        text = store.load(snapshot_id).files[PROMPT].content.decode()
        if "EMPTY_OUT" in text:
            return dict(status="completed", output=dict(answer="", score=0.0), elapsed=0.01)
        if "IMPROVED_V4" in text:
            score = 0.95
        elif "IMPROVED_V3" in text:
            score = 0.70
        elif "IMPROVED_V2" in text:
            score = 0.85
        elif "IMPROVED_V1" in text:
            score = 0.60
        else:
            score = 0.25
        return dict(status="completed", output=dict(answer=f"ans:{score}", score=score), elapsed=0.01)


class ScoreBenchmark(FourTrainBenchmark):
    def grade(self, task, output, *, timeout):
        payload = output["payload"]
        score = float(payload["score"]) if isinstance(payload, dict) else float(payload)
        return dict(scores={"score": score}, artifacts=[])
