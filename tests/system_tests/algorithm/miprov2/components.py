# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Offline test components for MIPROv2 runtime system tests."""

from __future__ import annotations

import copy
import json
import re
from pathlib import Path
from types import SimpleNamespace

import yaml

from corsi.algorithm.miprov2.config import DEFAULT_DEMO_START_MARKER
from corsi.contracts.interfaces import FilterOperator
from corsi.contracts.models import Decision
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore
from tests.support.paths import PROJECT
from tests.support.recipe_components import Benchmark as BaseBenchmark
from tests.support.recipe_components import OfflineModel, Usage
from tests.support.recipe_components import Target as BaseTarget

SEED_PROMPT = "prompts/system.md"
_INST_SCORE_RE = re.compile(r"INST_SCORE=(\d+(?:\.\d+)?)")


def recipe(config, tmp_path, **options):
    config = copy.deepcopy(config)
    overlay = yaml.safe_load((PROJECT / "corsi/algorithm/miprov2/recipe.yaml").read_text(encoding="utf-8"))
    config["orchestrator"] = overlay["orchestrator"]
    config["orchestrator"]["config"].update(
        {
            "auto": None,
            "max_bootstrapped_demos": 2,
            "max_labeled_demos": 1,
            "num_candidates": 4,
            "num_instruct_candidates": 3,
            "num_fewshot_candidates": 3,
            "num_trials": 4,
            "minibatch": True,
            "minibatch_size": 2,
            "minibatch_full_eval_steps": 2,
            "n_startup_trials": 2,
            "view_data_batch_size": 2,
            "max_summary_batches": 2,
            **options,
        }
    )
    config["loop"].update(max_attempts=10, max_retries=0)
    seed = tmp_path / "seed" / SEED_PROMPT
    seed.parent.mkdir(parents=True, exist_ok=True)
    seed.write_text("Seed baseline prompt INST_SCORE=20\n", encoding="utf-8")
    config["target"]["include"] = [SEED_PROMPT]
    config["target"]["adapter"] = dict(module=__name__, name="MIPROPromptTarget")
    config["worker"]["client"] = dict(module=__name__, name="MIPROOfflineModel")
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

    def _proposal_count(self) -> int:
        if not self.log.exists():
            return 0
        return sum(1 for line in self.log.read_text(encoding="utf-8").splitlines() if "Proposed Instruction:" in line)


class MIPROOfflineModel(_LoggingModel):
    """Deterministic Worker responding to DatasetSummary, ProgramDescription, and InstructionProposal."""

    async def invoke(self, *, messages):
        idx = self._record_call(messages)
        system = messages[0]["content"]
        user = messages[-1]["content"]

        if "write ONLY new, non-redundant observations" in system:
            reply = "COMPLETE"
        elif "write concise observations about the dataset" in system:
            reply = f"Observation #{idx}: short factual QA questions requiring exact answers."
        elif "synthesize them into a brief" in system:
            reply = "Concise factual QA dataset requiring direct, verified short answers."
        elif "Summarize in 2-4 sentences what this agent program" in system:
            reply = "Single-prompt QA solver mapping user questions to concise answers."
        elif "Proposed Instruction:" in user:
            prop_num = self._proposal_count()
            # Proposal 1 scores 45, Proposal 2 scores 80 (clear best instruction).
            score = 45 if prop_num == 1 else 80
            reply = f"Proposed Instruction: Reason step by step and output concise answer INST_SCORE={score}"
        else:
            reply = "Fallback response."
        return SimpleNamespace(content=reply, usage_metadata=Usage(), response_model="offline")


class MinimizeOfflineModel(_LoggingModel):
    """Worker for minimize benchmark where lower INST_SCORE is better (seed=20 -> proposal=5)."""

    async def invoke(self, *, messages):
        self._record_call(messages)
        system = messages[0]["content"]
        user = messages[-1]["content"]
        if "write ONLY new, non-redundant observations" in system:
            reply = "COMPLETE"
        elif "write concise observations" in system:
            reply = "Error minimization benchmark."
        elif "synthesize them into a brief" in system:
            reply = "Minimize error score tasks."
        elif "Summarize in 2-4 sentences" in system:
            reply = "Prompt solver minimizing error."
        elif "Proposed Instruction:" in user:
            prop_num = self._proposal_count()
            score = 5 if prop_num == 1 else 30
            reply = f"Minimize error carefully INST_SCORE={score}"
        else:
            reply = "ok"
        return SimpleNamespace(content=reply, usage_metadata=Usage(), response_model="offline")


class MIPROPromptTarget(BaseTarget):
    """Scores prompt based on INST_SCORE + bonus when few-shot demo block is present."""

    def execute(self, snapshot_id, task, *, timeout):
        directory = Path(self.runtime["directory"])
        store = SnapshotStore(directory, FileRules(lambda _: True, "miprov2-target"))
        text = store.load(snapshot_id).files[SEED_PROMPT].content.decode("utf-8")
        match = _INST_SCORE_RE.search(text)
        base = float(match.group(1)) if match else 10.0
        demo_count = text.count("### Example ")
        has_demo_marker = DEFAULT_DEMO_START_MARKER in text
        effective_score = base + (min(demo_count, 2) * 5.0 if has_demo_marker else 0.0)

        calls_log = directory / "target-calls.jsonl"
        with calls_log.open("a", encoding="utf-8") as stream:
            stream.write(
                json.dumps(
                    {
                        "snapshot_id": snapshot_id,
                        "task_id": task.task_id,
                        "split": task.split,
                        "score": effective_score,
                        "demo_count": demo_count,
                    }
                )
                + "\n"
            )
        answer = f"Answer for {task.task_id}: solved (score={effective_score:.1f})"
        prompt_text = f"Solve {task.task_id}"
        return {
            "status": "completed",
            "output": {
                "task_prompt": prompt_text,
                "answer": answer,
                "score": effective_score,
            },
            "elapsed": 0.01,
        }


class RejectAllFilter(FilterOperator):
    """Filter double rejecting every candidate to verify graceful rejection handling."""

    retry_safe = True

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        return {}

    def check(self, parent, candidate, diff, rollout, ctx):
        return Decision(False, "forced_filter_rejection")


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
            public_feedback={"note": "train public feedback", "observed_score": score},
        )


class MinimizeBenchmark(MultiSplitBenchmark):
    metrics = {"score": dict(unit="count", direction="minimize", aggregation="mean", zero_is_failure=False)}
    failure_scores = {"score": 100.0}
