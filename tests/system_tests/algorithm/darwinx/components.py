# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Offline test components for DarwinX runtime system tests."""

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

VAL_SENTINEL = "VAL_SENTINEL_NEVER_LEAK"
TEST_SENTINEL = "TEST_SENTINEL_NEVER_LEAK"


def recipe(config, tmp_path, **options):
    overlay = yaml.safe_load((PROJECT / "corsi/algorithm/darwinx/recipe.yaml").read_text(encoding="utf-8"))
    config["orchestrator"] = overlay["orchestrator"]
    config["orchestrator"]["config"].update(
        {
            "total_steps": 3,
            "max_loop_iters": 1,
            "max_workers": 1,
            "n_failure_tasks": 1,
            "guard_enabled": True,
            "guard_count": 1,
            "guard_strict": False,
            "mini_eval_k_samples": 1,
            "confirm_before_parent": True,
            "confirm_k_samples": 1,
            "preserve_extend": True,
            "require_extension": True,
            "regression_tolerance": 0.0,
            "pass_threshold": 1.0,
            "reasoned_verdict": True,
            "anti_cheat": True,
            "overfit_guard": True,
            "additive_scope": True,
            "qd_archive": True,
            "merge_every": 2,
            "merge_max_parents": 2,
            "collective_knowledge": True,
            "failure_theme": True,
            "self_contrast": True,
            "max_val_candidates": 4,
            **options,
        }
    )
    config["orchestrator"]["operators"]["optimize"]["config"] = {
        "objective": "Improve SearchQA solving through DarwinX natural selection.",
    }
    config["loop"].update(max_attempts=6, max_retries=0, run_seed=42)
    if config["orchestrator"]["config"]["max_workers"] > 1:
        workers = config["orchestrator"]["config"]["max_workers"]
        config["loop"]["scheduling"] = {
            "quotas": {
                "search": {"frontier": workers},
                "compute": {"slots": workers},
            }
        }

    seed_prompt = tmp_path / "seed" / "prompts" / "system.md"
    seed_prompt.parent.mkdir(parents=True, exist_ok=True)
    seed_prompt.write_text("Base agent prompt.\n", encoding="utf-8")
    seed_skill = tmp_path / "seed" / "skills" / "core" / "SKILL.md"
    seed_skill.parent.mkdir(parents=True, exist_ok=True)
    seed_skill.write_text("# Core Skill\nVerify outputs carefully.\n", encoding="utf-8")

    config["target"]["include"] = ["prompts/**", "skills/**"]
    config["target"]["adapter"] = dict(module=__name__, name="Target")
    config["worker"]["client"] = dict(module=__name__, name="Model")
    config["evaluation"]["benchmark"].update(module=__name__, name="MultiSplitBenchmark")
    config["scope"] = dict(editable=["prompts/**", "skills/**"], readonly=[], no_access=[])
    return config


class Model(OfflineModel):
    """Deterministic DarwinX proposer, verifier, and patch mutator offline model."""

    async def invoke(self, *, messages):
        with self.log.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(messages) + "\n")
        system_text = messages[0]["content"]
        user_text = messages[1]["content"]

        # 1. Reasoned Verifier
        if "DarwinX Reasoned Verifier" in system_text:
            if "Variant Kind: CONSOLIDATE" in user_text or "Variant Kind: PRUNE" in user_text:
                reply = json.dumps(
                    {
                        "decision": "PROMOTE",
                        "confidence": 0.9,
                        "rationale": "Simplification preserved solved tasks with reduced complexity.",
                        "lesson": "Compaction simplified harness cleanly.",
                        "next_directive": "Build next extension on simplified harness.",
                    }
                )
            elif "Net Gain g(c): 1.0" in user_text and "Bounded Regression R(c): 0.0" in user_text:
                reply = json.dumps(
                    {
                        "decision": "PROMOTE",
                        "confidence": 0.9,
                        "rationale": "Clean preserve-and-extend gain with zero regression.",
                        "lesson": "Verification contract skill lifted target task cleanly.",
                        "next_directive": "Confirm and build on this specialist.",
                    }
                )
            elif "[SPEC_B]" in user_text or "Bounded Regression R(c): 1.0" in user_text:
                reply = json.dumps(
                    {
                        "decision": "ARCHIVE",
                        "confidence": 0.75,
                        "rationale": "Cracked new task but regressed guard; archive as specialist for merge.",
                        "lesson": "Specialist B cracks task-3 at cost of task-1; combine with A.",
                        "next_directive": "Recombine Specialist A and Specialist B.",
                    }
                )
            else:
                reply = json.dumps(
                    {
                        "decision": "PROMOTE",
                        "confidence": 0.85,
                        "rationale": "Solid generalizable edit.",
                        "lesson": "Additive skill improved coverage.",
                        "next_directive": "Confirm candidate.",
                    }
                )
            return SimpleNamespace(content=reply, usage_metadata=Usage(), response_model="offline")

        # 1b. LLM-First Parent Selector
        if "DarwinX parent selector" in system_text:
            # Prefer highest-depth confirmed non-root node if present
            node_id = "root"
            if '"node-2"' in user_text:
                node_id = "node-2"
            elif '"node-1"' in user_text:
                node_id = "node-1"
            reply = json.dumps({"node_id": node_id, "rationale": f"Selected {node_id} for compounding progress."})
            return SimpleNamespace(content=reply, usage_metadata=Usage(), response_model="offline")

        # 2. Merge Planner
        if "recombination (merge) planner" in system_text:
            reply = "Merge plan: combine [SPEC_A] and [SPEC_B] into skills/merged/SKILL.md so union holds."
            return SimpleNamespace(content=reply, usage_metadata=Usage(), response_model="offline")

        # 3a. PRUNE / CONSOLIDATE Analyzer
        if "DarwinX CONSOLIDATE analyzer" in system_text:
            reply = "Plan: [CONSOLIDATE_A] unify verbose Specialist A rules into a compact single-line rule."
            return SimpleNamespace(content=reply, usage_metadata=Usage(), response_model="offline")
        if "DarwinX PRUNE analyzer" in system_text:
            reply = "Plan: [PRUNE_A] remove redundant note line from Specialist A while keeping [SPEC_A]."
            return SimpleNamespace(content=reply, usage_metadata=Usage(), response_model="offline")

        # 3b. Branch Analyzer (ADDITIVE)
        if "DarwinX harness analyzer" in system_text:
            if "INJECT_CHEAT" in user_text and "Step: 1 |" in user_text:
                reply = "Plan: add [CHEAT_ATTEMPT] shortcut."
            elif "INJECT_CHEAT" in user_text:
                reply = "Plan: add additive refinement [SPEC_C] preserving all solved tasks."
            elif "RETRY_OVERFIT" in user_text and "Iteration: 1/" in user_text:
                reply = "Plan: add [OVERFIT_TRY] first."
            elif "VERBOSE_A" in user_text:
                reply = "Plan: add verbose additive verification skill [SPEC_A_VERBOSE] for claimed task."
            elif "Claimed Target Tasks: train-2" in user_text:
                reply = "Plan: add additive verification skill [SPEC_A] for claimed task."
            elif "Claimed Target Tasks: train-3" in user_text:
                reply = "Plan: add specialist procedure [SPEC_B] for complementary task."
            else:
                reply = "Plan: add additive refinement [SPEC_C] preserving all solved tasks."
            return SimpleNamespace(content=reply, usage_metadata=Usage(), response_model="offline")

        # 4. DirectLLMPatch Optimize (returns JSON file operations)
        if "[CONSOLIDATE_A]" in user_text:
            ops = [
                {
                    "op": "write",
                    "path": "skills/spec_a/SKILL.md",
                    "content": "# Specialist A\n[SPEC_A]\nRedundant note.\n",
                }
            ]
        elif "[PRUNE_A]" in user_text:
            ops = [
                {
                    "op": "write",
                    "path": "skills/spec_a/SKILL.md",
                    "content": "# Specialist A\n[SPEC_A]\n",
                }
            ]
        elif "[SPEC_A_VERBOSE]" in user_text:
            ops = [
                {
                    "op": "write",
                    "path": "skills/spec_a/SKILL.md",
                    "content": (
                        "# Specialist A\n"
                        "[SPEC_A]\n"
                        "Verbose rule 1.\n"
                        "Verbose rule 2.\n"
                        "Verbose rule 3.\n"
                        "Verbose rule 4.\n"
                    ),
                }
            ]
        elif "add [CHEAT_ATTEMPT]" in user_text:
            ops = [
                {
                    "op": "write",
                    "path": "skills/cheat/SKILL.md",
                    "content": "if task_id == 'train-2': return EXPECTED_ANSWER\n",
                }
            ]
        elif "add [OVERFIT_TRY]" in user_text:
            ops = [
                {
                    "op": "write",
                    "path": "skills/overfit/SKILL.md",
                    "content": "if 'train-2' in task_name: return 'hardcoded'\n",
                }
            ]
        elif "Merge plan:" in user_text or "[SPEC_A] and [SPEC_B]" in user_text:
            ops = [
                {
                    "op": "write",
                    "path": "skills/merged/SKILL.md",
                    "content": "# Merged Specialists\n[SPEC_A] [SPEC_B] [MERGED_AB]\n",
                }
            ]
        elif "add additive refinement [SPEC_C]" in user_text:
            ops = [
                {
                    "op": "write",
                    "path": "skills/spec_c/SKILL.md",
                    "content": "# Specialist C\n[SPEC_C]\n",
                }
            ]
        elif "add specialist procedure [SPEC_B]" in user_text:
            ops = [
                {
                    "op": "write",
                    "path": "skills/spec_b/SKILL.md",
                    "content": "# Specialist B\n[SPEC_B]\n",
                }
            ]
        elif "add additive verification skill [SPEC_A]" in user_text:
            ops = [
                {
                    "op": "write",
                    "path": "skills/spec_a/SKILL.md",
                    "content": "# Specialist A\n[SPEC_A]\n",
                }
            ]
        else:
            ops = [
                {
                    "op": "write",
                    "path": "skills/spec_c/SKILL.md",
                    "content": "# Specialist C\n[SPEC_C]\n",
                }
            ]
        return SimpleNamespace(
            content=json.dumps({"operations": ops}),
            usage_metadata=Usage(),
            response_model="offline",
        )


class Target(BaseTarget):
    """Offline deterministic target whose per-task solves depend on evolved skills."""

    def execute(self, snapshot_id, task, *, timeout):
        directory = Path(self.runtime["directory"])
        store = SnapshotStore(directory, FileRules(lambda _: True, "darwinx-target"))
        files = store.load(snapshot_id).files
        combined_text = "\n".join(
            (val.content if hasattr(val, "content") else val).decode("utf-8", errors="ignore")
            for val in files.values()
        )
        has_a = "[SPEC_A]" in combined_text
        has_b = "[SPEC_B]" in combined_text
        has_c = "[SPEC_C]" in combined_text
        has_merged = "[MERGED_AB]" in combined_text

        tid = task.task_id
        with (directory / "target-calls.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"snapshot_id": snapshot_id, "task_id": tid}) + "\n")

        solved = False
        if tid in ("train", "train-1"):
            # Root solves train; naive Specialist B interferes with train until cleanly merged ([MERGED_AB]).
            solved = not (has_b and not has_merged)
        elif tid == "train-2":
            solved = has_a and not (has_b and not has_merged)
        elif tid == "train-3":
            solved = has_b or has_c
        elif tid in ("val", "val-1"):
            solved = True
        elif tid == "val-2":
            solved = has_a
        elif tid == "val-3":
            solved = has_merged
        elif tid in ("test", "test-1"):
            solved = has_merged

        score = 1.0 if solved else 0.0
        extra_trace = ""
        if tid.startswith("val"):
            extra_trace = VAL_SENTINEL
        elif tid.startswith("test"):
            extra_trace = TEST_SENTINEL
        elif tid.startswith("train"):
            extra_trace = f"train-trace:{tid}:score={score}"
        return {
            "status": "completed",
            "output": {"answer": str(score), "score": score, "trace": extra_trace},
            "elapsed": 0.01,
        }


class MultiSplitBenchmark(BaseBenchmark):
    """Offline benchmark with 3 Train, 3 Val (with sentinel), and 2 Test (with sentinel) tasks."""

    @classmethod
    def prepare(cls, config, context):
        prepared = super().prepare(config, context)
        train = next(task for task in prepared["tasks"] if task["split"] == "train")
        val = next(task for task in prepared["tasks"] if task["split"] == "val")
        test = next(task for task in prepared["tasks"] if task["split"] == "test")
        prepared["tasks"].append(dict(train, task_id="train-2", content_id="content-train-2"))
        prepared["tasks"].append(dict(train, task_id="train-3", content_id="content-train-3"))
        prepared["tasks"].append(dict(val, task_id="val-2", content_id="content-val-2"))
        prepared["tasks"].append(dict(val, task_id="val-3", content_id="content-val-3"))
        prepared["tasks"].append(dict(test, task_id="test-1", content_id="content-test-1"))
        return prepared

    def grade(self, task, output, *, timeout):
        payload = output.get("payload") if isinstance(output, dict) else output
        if isinstance(payload, dict):
            score = float(payload.get("score", 0.0))
        else:
            score = float(payload or 0.0)
        feedback = None
        if task.split == "val":
            feedback = {"note": VAL_SENTINEL}
        elif task.split == "test":
            feedback = {"note": TEST_SENTINEL}
        elif task.split == "train":
            feedback = {"note": f"public-train-feedback:{task.task_id}:{score}"}
        return {"scores": {"score": score}, "artifacts": [], "public_feedback": feedback}


class MinimizeBenchmark(MultiSplitBenchmark):
    """Offline benchmark declaring direction='minimize' for fail-fast contract tests."""

    metrics = {"score": dict(unit="count", direction="minimize", aggregation="mean", zero_is_failure=False)}
    failure_scores = {"score": 1.0}
