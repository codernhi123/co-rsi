# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Offline test components for AutoSaddler end-to-end system tests."""

from __future__ import annotations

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

VAL_SENTINEL = "VAL_SENTINEL_AUTOSADDLER_NO_LEAK"
TEST_SENTINEL = "TEST_SENTINEL_AUTOSADDLER_NO_LEAK"


def recipe(config, tmp_path, **options):
    overlay = yaml.safe_load((PROJECT / "corsi/algorithm/autosaddler/recipe.yaml").read_text(encoding="utf-8"))
    config["orchestrator"] = overlay["orchestrator"]
    config["orchestrator"]["config"].update(
        {
            "max_iterations": 3,
            "task_selection": "fixed",
            "batch_size": 2,
            "capability_phase_iterations": 1,
            "development_policy": "full_on_accept",
            "pass_threshold": 1.0,
            "enable_reflection": True,
            "enable_composition": True,
            "skip_evolve_when_single_parent": True,
            "enforce_steering_scope": True,
            "steering_forbidden_extensions": [".py"],
            "anti_cheating": True,
            "verify_python_syntax": True,
            "verify_json_and_hooks": True,
            "session_retries": 1,
            **options,
        }
    )
    config["orchestrator"]["operators"]["optimize"]["config"] = {
        "objective": "Optimize harness prompts and tools with AutoSaddler.",
    }
    config["loop"].update(max_attempts=6, max_retries=0, run_seed=42)
    config["loop"].setdefault("budget", {})["price_file"] = str(PROJECT / "corsi/substrate/model/model_prices.example.yaml")

    seed_dir = tmp_path / "seed"
    (seed_dir / "prompts").mkdir(parents=True, exist_ok=True)
    (seed_dir / "tools").mkdir(parents=True, exist_ok=True)
    (seed_dir / "prompts" / "system.md").write_text("Base prompt.\n", encoding="utf-8")
    (seed_dir / "tools" / "search.py").write_text("def search(q):\n    return q\n", encoding="utf-8")
    (seed_dir / "hook.json").write_text('{"hooks": {"PreToolUse": []}}\n', encoding="utf-8")

    config["target"]["include"] = ["prompts/**", "tools/**", "hook.json"]
    config["target"]["adapter"] = dict(module=__name__, name="Target")
    config["worker"]["client"] = dict(module=__name__, name="Model")
    config["evaluation"]["benchmark"].update(module=__name__, name="MultiSplitBenchmark")
    config["scope"] = dict(editable=["prompts/**", "tools/**", "hook.json"], readonly=[], no_access=[])
    return config


class Model(OfflineModel):
    """Deterministic AutoSaddler model driving evolve, diagnose_patch, optimize, and reflect."""

    async def invoke(self, *, messages):
        with self.log.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(messages) + "\n")
        system_text = messages[0]["content"]
        user_text = messages[1]["content"]

        # 1. Evolution Session
        if "# Evolution Session" in system_text:
            if "FORCE_INVALID_EVOLVE_JSON" in self.log.parent.name:
                return SimpleNamespace(
                    content="not-valid-json-for-evolution",
                    usage_metadata=Usage(),
                    response_model="offline",
                )
            # When both C1 (tool fix) and C2 (steering fix) are accepted, compose them on iter >= 2
            if '"C1"' in user_text and '"C2"' in user_text and '"prompts/system.md"' in user_text:
                reply = json.dumps(
                    {
                        "parent_ids": ["C1", "C2"],
                        "component_sources": {"prompts/system.md": "C2"},
                        "rationale": "Compose C2 steering prompt onto C1 capability tool fix.",
                    }
                )
            elif '"C1"' in user_text:
                reply = json.dumps(
                    {
                        "parent_ids": ["C1"],
                        "component_sources": {},
                        "rationale": "Continue from accepted C1 with improved dev score.",
                    }
                )
            else:
                reply = json.dumps(
                    {
                        "parent_ids": ["C0"],
                        "component_sources": {},
                        "rationale": "Start from seed C0.",
                    }
                )
            return SimpleNamespace(content=reply, usage_metadata=Usage(), response_model="offline")

        # 2. Reflection Session
        if "# Reflection Session" in system_text:
            # Pick a valid training case ID from the current iteration's mini-batch
            case_id = "train-case-1"
            match = re.search(r"Training Mini-Batch Cases:\s*(\[.*?\])", user_text)
            if match:
                parsed = json.loads(match.group(1))
                if isinstance(parsed, list) and parsed:
                    case_id = str(parsed[0])
            accepted = "accepted=True" in user_text
            reply = json.dumps(
                {
                    "lessons": [
                        {
                            "scope": "component",
                            "attribution": "true_fix" if accepted else "insufficient",
                            "statement": (
                                "Targeted fix improved training mini-batch and generalized on dev."
                                if accepted
                                else "Weak patch failed to move mini-batch score; try stronger guidance."
                            ),
                            "evidence_case_ids": [case_id],
                        }
                    ]
                }
            )
            return SimpleNamespace(content=reply, usage_metadata=Usage(), response_model="offline")

        # 3. Diagnosis-Patch Session
        if "# Diagnosis-Patch Session" in system_text:
            if "INJECT_CHEAT_CASE" in user_text:
                reply = json.dumps(
                    {
                        "intent": "Hardcode training case",
                        "diagnosis": "Hardcode case identifier",
                        "expected_effect": "Should be blocked by anti_cheating",
                        "patch_category": "prompt",
                        "patch_subtype": "prompt_rule_addition",
                        "target_case_ids": ["train-case-1"],
                        "edit_plan": "INJECT_CHEAT_OP: write train-case-1 into prompts/system.md",
                    }
                )
            elif "Active Patch Phase: CAPABILITY" in user_text:
                reply = json.dumps(
                    {
                        "intent": "Add full-history search filter capability in tools/search.py",
                        "diagnosis": "tools/search.py misses filtered lookup on train-case-1/train-case-2.",
                        "expected_effect": "Fixes capability failures without regressing passing cases.",
                        "patch_category": "tool",
                        "patch_subtype": "implementation_fix",
                        "target_case_ids": ["train-case-1"],
                        "edit_plan": "CAPABILITY_FIX_OP: add [CAP_TOOL] filter in tools/search.py",
                    }
                )
            elif "FORCE_STEERING_PY_VIOLATION" in user_text:
                reply = json.dumps(
                    {
                        "intent": "Illegal python edit during steering phase",
                        "diagnosis": "Attempt forbidden python edit in steering phase",
                        "expected_effect": "Should be blocked by steering_scope verifier",
                        "patch_category": "tool",
                        "patch_subtype": "implementation_fix",
                        "target_case_ids": ["train-case-3"],
                        "edit_plan": "STEERING_PY_VIOLATION_OP: modify tools/search.py during steering phase",
                    }
                )
            elif "Iteration: 1" in user_text:
                reply = json.dumps(
                    {
                        "intent": "Add steering prompt guidance for ambiguous requests",
                        "diagnosis": "prompts/system.md lacks steering guidance for train-case-3/train-case-4.",
                        "expected_effect": "Resolves steering cases cleanly.",
                        "patch_category": "prompt",
                        "patch_subtype": "prompt_rule_addition",
                        "target_case_ids": ["train-case-3"],
                        "edit_plan": "STEERING_PROMPT_OP: add [STEER_PROMPT] rule to prompts/system.md",
                    }
                )
            else:
                reply = json.dumps(
                    {
                        "intent": "Add PreToolUse hook reminder",
                        "diagnosis": "hook.json lacks reminder before search tool.",
                        "expected_effect": "Completes remaining failures.",
                        "patch_category": "middleware",
                        "patch_subtype": "pre_tool_use_hook",
                        "target_case_ids": ["train-case-1"],
                        "edit_plan": "STEERING_HOOK_OP: add PreToolUse reminder [STEER_HOOK] in hook.json",
                    }
                )
            return SimpleNamespace(content=reply, usage_metadata=Usage(), response_model="offline")

        # 4. Optimize (AutoSaddlerEditor LLM patch)
        if "INJECT_CHEAT_OP" in user_text:
            ops = [
                {
                    "op": "write",
                    "path": "prompts/system.md",
                    "content": "Base prompt.\nSpecial rule for train-case-1.\n",
                }
            ]
        elif "STEERING_PY_VIOLATION_OP" in user_text:
            ops = [
                {
                    "op": "write",
                    "path": "tools/search.py",
                    "content": "def search(q):\n    # illegal steering python edit\n    return q.strip()\n",
                }
            ]
        elif "CAPABILITY_FIX_OP" in user_text:
            ops = [
                {
                    "op": "write",
                    "path": "tools/search.py",
                    "content": "def search(q):\n    # [CAP_TOOL]\n    return q.strip()\n",
                }
            ]
        elif "STEERING_PROMPT_OP" in user_text:
            ops = [
                {
                    "op": "write",
                    "path": "prompts/system.md",
                    "content": "Base prompt.\n[STEER_PROMPT] Clarify ambiguous queries.\n",
                }
            ]
        else:
            hook_doc = {
                "hooks": {
                    "PreToolUse": [
                        {
                            "matcher": "search.*",
                            "hooks": [{"type": "reminder", "reminder": "[STEER_HOOK] Verify search filters."}],
                        }
                    ]
                }
            }
            ops = [
                {
                    "op": "write",
                    "path": "hook.json",
                    "content": json.dumps(hook_doc, indent=2) + "\n",
                }
            ]
        return SimpleNamespace(
            content=json.dumps({"operations": ops}),
            usage_metadata=Usage(),
            response_model="offline",
        )


class Target(BaseTarget):
    """Offline deterministic target driven by capability tool, steering prompt, and hook patches."""

    def execute(self, snapshot_id, task, *, timeout):
        directory = Path(self.runtime["directory"])
        store = SnapshotStore(directory, FileRules(lambda _: True, "autosaddler-target"))
        files = store.load(snapshot_id).files
        combined = "\n".join(
            (val.content if hasattr(val, "content") else val).decode("utf-8", errors="ignore")
            for val in files.values()
        )
        has_cap = "[CAP_TOOL]" in combined
        has_steer = "[STEER_PROMPT]" in combined
        has_hook = "[STEER_HOOK]" in combined

        tid = task.task_id
        with (directory / "target-calls.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"snapshot_id": snapshot_id, "task_id": tid}) + "\n")

        solved = False
        if tid == "train-case-1":
            solved = has_cap
        elif tid == "train-case-2":
            solved = has_cap and has_hook
        elif tid == "train-case-3":
            solved = has_steer
        elif tid == "train-case-4":
            solved = has_cap and has_steer
        elif tid == "val-case-1":
            solved = True
        elif tid == "val-case-2":
            solved = has_cap
        elif tid == "val-case-3":
            solved = has_cap and has_steer
        elif tid == "val-case-4":
            solved = has_cap and has_steer and has_hook
        elif tid.startswith("test"):
            solved = has_cap and has_steer

        score = 1.0 if solved else 0.0
        if tid.startswith("val"):
            trace = VAL_SENTINEL
        elif tid.startswith("test"):
            trace = TEST_SENTINEL
        else:
            trace = f"train-trace:{tid}:cap={has_cap}:steer={has_steer}:score={score}"
        return {
            "status": "completed",
            "output": {"answer": str(score), "score": score, "trace": trace},
            "elapsed": 0.01,
        }


class MultiSplitBenchmark(BaseBenchmark):
    """Offline benchmark with 4 Train, 4 Val (with sentinel), and 2 Test (with sentinel) tasks."""

    @classmethod
    def prepare(cls, config, context):
        prepared = super().prepare(config, context)
        train = next(task for task in prepared["tasks"] if task["split"] == "train")
        val = next(task for task in prepared["tasks"] if task["split"] == "val")
        test = next(task for task in prepared["tasks"] if task["split"] == "test")
        prepared["tasks"] = [
            dict(train, task_id="train-case-1", content_id="content-train-1"),
            dict(train, task_id="train-case-2", content_id="content-train-2"),
            dict(train, task_id="train-case-3", content_id="content-train-3"),
            dict(train, task_id="train-case-4", content_id="content-train-4"),
            dict(val, task_id="val-case-1", content_id="content-val-1"),
            dict(val, task_id="val-case-2", content_id="content-val-2"),
            dict(val, task_id="val-case-3", content_id="content-val-3"),
            dict(val, task_id="val-case-4", content_id="content-val-4"),
            dict(test, task_id="test-case-1", content_id="content-test-1"),
            dict(test, task_id="test-case-2", content_id="content-test-2"),
        ]
        return prepared

    def grade(self, task, output, *, timeout):
        payload = output.get("payload") if isinstance(output, dict) else output
        score = float(payload.get("score", 0.0)) if isinstance(payload, dict) else float(payload or 0.0)
        if task.split == "val":
            feedback = {"note": VAL_SENTINEL}
        elif task.split == "test":
            feedback = {"note": TEST_SENTINEL}
        else:
            feedback = {"note": f"public-train-feedback:{task.task_id}:{score}"}
        return {"scores": {"score": score}, "artifacts": [], "public_feedback": feedback}


class TrainOnlyBenchmark(MultiSplitBenchmark):
    """Offline benchmark with Train tasks only (no Validation split) for development_policy='never'."""

    @classmethod
    def prepare(cls, config, context):
        prepared = super().prepare(config, context)
        prepared["tasks"] = [task for task in prepared["tasks"] if task["split"] == "train"]
        return prepared
