# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Offline test components for TextGrad runtime system tests."""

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
    overlay = yaml.safe_load((PROJECT / "corsi/algorithm/textgrad/recipe.yaml").read_text(encoding="utf-8"))
    config["orchestrator"] = overlay["orchestrator"]
    config["orchestrator"]["config"].update(
        {
            "max_epochs": 1,
            "batch_size": 2,
            "steps_per_epoch": 2,
            "shuffle": True,
            "run_validation": True,
            "val_every_n_steps": 1,
            "backward_hops": 2,
            "gradient_reduction": "sum",
            "skip_perfect_samples": False,
            "momentum_window": 0,
            "gradient_memory": 0,
            "constraints": [],
            "in_context_examples": [],
            "max_parse_retries": 1,
            **options,
        }
    )
    config["loop"].update(max_attempts=10, max_retries=0)
    seed = tmp_path / "seed" / SEED_PROMPT
    seed.parent.mkdir(parents=True, exist_ok=True)
    seed.write_text("Seed prompt QUALITY=10 VAL=10\n", encoding="utf-8")
    config["target"]["include"] = [SEED_PROMPT]
    config["target"]["adapter"] = dict(module=__name__, name="PromptScoreTarget")
    config["worker"]["client"] = dict(module=__name__, name="TextGradOfflineModel")
    config["evaluation"]["benchmark"].update(module=__name__, name="MultiSplitBenchmark")
    config["scope"] = dict(editable=[SEED_PROMPT], readonly=[], no_access=[])
    return config


class _LoggingModel(OfflineModel):
    def _record_call(self, messages) -> int:
        idx = 0
        if self.log.exists():
            idx = len(self.log.read_text(encoding="utf-8").splitlines())
        with self.log.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(messages) + "\n")
        return idx

    def _step_index(self, messages) -> int:
        if not self.log.exists():
            return 0
        count = 0
        for line in self.log.read_text(encoding="utf-8").splitlines():
            if "<IMPROVED_VARIABLE>" in line:
                count += 1
        return count


class TextGradOfflineModel(_LoggingModel):
    """Deterministic Worker handling Hop-1, Hop-2, Reduce-Mean, and TGD updates."""

    async def invoke(self, *, messages):
        idx = self._record_call(messages)
        system = messages[0]["content"]
        user = messages[-1]["content"]

        if "TextGrad feedback synthesizer" in system:
            reply = f"Summarized batch gradient #{idx}: emphasize concise verification."
        elif "TextGrad backward critic" in system:
            if "<INPUTS_TO_FUNCTION>" in user:
                reply = f"Hop1 feedback #{idx}: answer missed exact match format."
            else:
                reply = f"Hop2 gradient #{idx}: instruct model to verify final value."
        else:
            tgd_num = self._step_index(messages)
            score = 25 + tgd_num * 15
            reply = f"<IMPROVED_VARIABLE>TextGrad prompt step={tgd_num} QUALITY={score} VAL={score}</IMPROVED_VARIABLE>"
        return SimpleNamespace(content=reply, usage_metadata=Usage(), response_model="offline")


class RevertAndTieModel(_LoggingModel):
    """Produces: step 0 improve (40), step 1 regress (20 -> revert), step 2 tie (40 -> accept), step 3 improve (65)."""

    async def invoke(self, *, messages):
        idx = self._record_call(messages)
        system = messages[0]["content"]
        if "TextGrad backward critic" in system:
            reply = f"Gradient #{idx}: refine reasoning instructions."
        else:
            tgd_num = self._step_index(messages)
            targets = [(40, 40), (20, 20), (45, 40), (65, 65)]
            q_score, v_score = targets[min(tgd_num - 1, len(targets) - 1)]
            reply = (
                f"<IMPROVED_VARIABLE>Step {tgd_num} prompt QUALITY={q_score} VAL={v_score}</IMPROVED_VARIABLE>"
            )
        return SimpleNamespace(content=reply, usage_metadata=Usage(), response_model="offline")


class ParseFailureModel(_LoggingModel):
    """Never outputs <IMPROVED_VARIABLE> tags so Optimize safely yields no_change."""

    async def invoke(self, *, messages):
        idx = self._record_call(messages)
        system = messages[0]["content"]
        if "TextGrad backward critic" in system:
            reply = f"Gradient #{idx}: fix formatting."
        else:
            reply = "Here is an untagged response without markers."
        return SimpleNamespace(content=reply, usage_metadata=Usage(), response_model="offline")


class MinimizeOfflineModel(_LoggingModel):
    """Produces lower scores on minimize benchmarks: step 0 (5 -> accept), step 1 (20 -> revert)."""

    async def invoke(self, *, messages):
        idx = self._record_call(messages)
        system = messages[0]["content"]
        if "TextGrad backward critic" in system:
            reply = f"Gradient #{idx}: reduce latency error."
        else:
            tgd_num = self._step_index(messages)
            val = 5 if tgd_num == 1 else 20
            reply = f"<IMPROVED_VARIABLE>Min prompt #{tgd_num} QUALITY={val} VAL={val}</IMPROVED_VARIABLE>"
        return SimpleNamespace(content=reply, usage_metadata=Usage(), response_model="offline")


class InterruptAfterFirstStepModel(TextGradOfflineModel):
    """Raises KeyboardInterrupt on the second TGD step to test mid-run resume."""

    async def invoke(self, *, messages):
        system = messages[0]["content"]
        flag = self.log.parent / "interrupted.flag"
        if "TextGrad variable updater" in system:
            tgd_count = 0
            if self.log.exists():
                for line in self.log.read_text(encoding="utf-8").splitlines():
                    if "<IMPROVED_VARIABLE>" in line:
                        tgd_count += 1
            if tgd_count >= 1 and not flag.exists():
                flag.write_text("interrupted", encoding="utf-8")
                raise KeyboardInterrupt("simulated mid-run crash")
        return await super().invoke(messages=messages)


class PromptScoreTarget(BaseTarget):
    """Scores each snapshot from QUALITY (train) and VAL (val) markers and records all calls."""

    def execute(self, snapshot_id, task, *, timeout):
        directory = Path(self.runtime["directory"])
        store = SnapshotStore(directory, FileRules(lambda _: True, "textgrad-test"))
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
        return {
            "status": "completed",
            "output": {
                "task_prompt": f"Solve {task.task_id}",
                "answer": f"pred-{int(score)}",
                "score": score,
            },
            "elapsed": 0.01,
        }


class MultiSplitBenchmark(BaseBenchmark):
    """Provides 4 Train, 2 Val, and 1 Sealed Test task with public Train feedback."""

    @classmethod
    def prepare(cls, config, context):
        prepared = super().prepare(config, context)
        train = next(task for task in prepared["tasks"] if task["split"] == "train")
        val = next(task for task in prepared["tasks"] if task["split"] == "val")
        for idx in (2, 3, 4):
            prepared["tasks"].append(dict(train, task_id=f"train-{idx}", content_id=f"content-train-{idx}"))
        prepared["tasks"].append(dict(val, task_id="val-2", content_id="content-val-2"))
        return prepared

    def grade(self, task, output, *, timeout):
        payload = output.get("payload")
        score = float(payload.get("score", 0.0)) if isinstance(payload, dict) else float(payload)
        return dict(
            scores={"score": score},
            artifacts=[],
            public_feedback={"expected": "100", "observed_score": score},
        )


class MinimizeScoreBenchmark(MultiSplitBenchmark):
    """Benchmark whose primary metric direction is minimize (lower score is better)."""

    metrics = {"score": dict(unit="count", direction="minimize", aggregation="mean", zero_is_failure=False)}
    failure_scores = {"score": 100.0}
