# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Offline deterministic components for ModularRSI system tests."""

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


def recipe(config, tmp_path: Path, **options):
    overlay = yaml.safe_load((PROJECT / "corsi/algorithm/modular_rsi/recipe.yaml").read_text(encoding="utf-8"))
    config["orchestrator"] = overlay["orchestrator"]
    modules_default = {
        "agent_loop": ["prompts/loop.md"],
        "tools": ["tools/helper.py"],
    }
    config["orchestrator"]["config"].update(
        {
            "epochs": 1,
            "batch_size": 2,
            "k_rollouts": 2,
            "max_lanes": 2,
            "locked_module": None,
            "modules": modules_default,
            "enable_cross_module_integration": True,
            "integration_epochs": 1,
            "enable_function_merge": False,
            "enable_efficiency_analysis": True,
            "enable_trajectory_memory": True,
            "enable_program_check": True,
            "enable_diff_review": True,
            "enable_execution_validation": True,
            "execution_val_samples": 1,
            "max_impl_retries": 2,
            "max_gate_repairs": 1,
            "enable_confirm_rollback": False,
            "validate_on_val": True,
            "shuffle_tasks": False,
            **options,
        }
    )
    config["loop"].update(
        max_attempts=30,
        max_retries=0,
        scheduling={"quotas": {"search": {"frontier": 2}, "compute": {"slots": 2}}},
    )

    seed_dir = tmp_path / "seed"
    (seed_dir / "prompts").mkdir(parents=True, exist_ok=True)
    (seed_dir / "tools").mkdir(parents=True, exist_ok=True)
    (seed_dir / "prompts" / "loop.md").write_text("Baseline agent loop instructions.\n", encoding="utf-8")
    (seed_dir / "tools" / "helper.py").write_text("def run_tool(x):\n    return x\n", encoding="utf-8")

    config["target"]["source"] = str(seed_dir)
    config["target"]["include"] = ["prompts/**", "tools/**"]
    config["target"]["adapter"] = dict(module=__name__, name="ModularTarget")
    config["worker"]["client"] = dict(module=__name__, name="ModularModel")
    config["evaluation"]["benchmark"].update(module=__name__, name="ModularBenchmark")
    config["scope"] = dict(editable=["prompts/**", "tools/**"], readonly=[], no_access=[])
    return config


class ModularTarget(BaseTarget):
    """Deterministic multi-module target with controllable pass/fail spread and runtime crash."""

    def execute(self, snapshot_id, task, *, timeout):
        directory = Path(self.runtime["directory"])
        store = SnapshotStore(directory, FileRules(lambda _: True, "modular-rsi-test"))
        snap = store.load(snapshot_id)
        loop_raw = snap.files.get("prompts/loop.md")
        tool_raw = snap.files.get("tools/helper.py")
        loop_text = (loop_raw.content if hasattr(loop_raw, "content") else (loop_raw or b"")).decode("utf-8")
        tool_text = (tool_raw.content if hasattr(tool_raw, "content") else (tool_raw or b"")).decode("utf-8")

        calls_file = directory / "target-calls.jsonl"
        with calls_file.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"snapshot": snapshot_id, "task_id": task.task_id, "split": task.split}) + "\n")

        # Simulate runtime crash if CRASH_BUG marker is present (tests Execution Validation + Gate Repair!)
        if "CRASH_BUG" in tool_text:
            return {
                "status": "failed",
                "error": "AttributeError: simulated tool crash",
                "elapsed": 0.01,
            }

        has_loop_fix = "LOOP_GUARD" in loop_text
        has_novel_note = "prompts/checklist.md" in snap.files
        has_tool_fix = "TOOL_ROBUST" in tool_text
        has_integ = "INTEGRATED_COHERENT" in loop_text
        has_merged = "MERGED_CLEAN" in loop_text
        has_bad_regress = "REGRESS_BAD" in loop_text

        # Deterministic per-call counter per (snapshot_id, task_id) to create mixed K-roll spread on baseline!
        counter_path = directory / "roll-counts.json"
        counts = json.loads(counter_path.read_text(encoding="utf-8")) if counter_path.exists() else {}
        key = f"{snapshot_id}:{task.task_id}"
        roll_num = counts.get(key, 0)
        counts[key] = roll_num + 1
        counter_path.write_text(json.dumps(counts), encoding="utf-8")

        if has_bad_regress:
            return {
                "status": "completed",
                "output": {"score": 0.0, "n_episodes": 12, "note": "regressed output"},
                "elapsed": 0.01,
            }

        if task.split == "val":
            score = 0.25
            if has_loop_fix:
                score += 0.25
            if has_novel_note:
                score += 0.10
            if has_tool_fix:
                score += 0.25
            if has_integ:
                score += 0.10
            if has_merged:
                score += 0.05
            return {
                "status": "completed",
                "output": {"score": round(min(1.0, score), 4), "n_episodes": 6},
                "elapsed": 0.01,
            }

        # Train tasks: train-1 = mixed (roll 0 pass, roll 1 fail on baseline), train-2 = fail or wasteful pass
        if task.task_id == "train-1":
            passed = has_loop_fix or (roll_num % 2 == 0)
            return {
                "status": "completed",
                "output": {
                    "score": 1.0 if passed else 0.0,
                    "n_episodes": 8,
                    "note": "verified" if passed else "skipped verification",
                },
                "elapsed": 0.01,
            }
        if task.task_id == "train-2":
            if has_tool_fix and has_loop_fix:
                return {
                    "status": "completed",
                    "output": {"score": 1.0, "n_episodes": 5, "note": "clean execution"},
                    "elapsed": 0.01,
                }
            if has_tool_fix:
                return {
                    "status": "completed",
                    "output": {
                        "score": 1.0,
                        "n_episodes": 40,
                        "repeated_command_ratio": 0.65,
                        "note": "wasteful retry",
                    },
                    "elapsed": 0.01,
                }
            return {
                "status": "completed",
                "output": {"score": 0.0, "n_episodes": 15, "note": "tool parse failed"},
                "elapsed": 0.01,
            }

        return {
            "status": "completed",
            "output": {"score": 1.0, "n_episodes": 5},
            "elapsed": 0.01,
        }


class ModularBenchmark(BaseBenchmark):
    """Provides train, val, and sealed test tasks."""

    @classmethod
    def prepare(cls, config, context):
        prepared = super().prepare(config, context)
        by_split = {task["split"]: task for task in prepared["tasks"]}
        train_tpl = by_split["train"]
        val_tpl = by_split["val"]
        test_tpl = by_split["test"]
        prepared["tasks"] = [
            dict(train_tpl, task_id="train-1", content_id="content-train-1", public_input={"question": "TRAIN_Q1"}),
            dict(train_tpl, task_id="train-2", content_id="content-train-2", public_input={"question": "TRAIN_Q2"}),
            dict(
                val_tpl,
                task_id="val-1",
                content_id="content-val-1",
                public_input={"question": "VAL_SENTINEL_NEVER_LEAK"},
            ),
            dict(
                val_tpl,
                task_id="val-2",
                content_id="content-val-2",
                public_input={"question": "VAL_SENTINEL_NEVER_LEAK"},
            ),
            dict(
                test_tpl,
                task_id="test-1",
                content_id="content-test-1",
                public_input={"question": "TEST_SENTINEL_NEVER_LEAK"},
            ),
        ]
        return prepared

    def grade(self, task, output, *, timeout):
        payload = output.get("payload") if isinstance(output, dict) else output
        if isinstance(payload, dict):
            score = float(payload.get("score", 0.0))
            return {
                "scores": {"score": score},
                "public_feedback": {k: v for k, v in payload.items() if k != "score"},
                "artifacts": [],
            }
        return {"scores": {"score": float(payload or 0.0)}, "artifacts": []}


class ConfirmRollbackBenchmark(ModularBenchmark):
    """Provides 3 train tasks (train-3 always passes on baseline) to exercise default confirm_min_shared=3."""

    @classmethod
    def prepare(cls, config, context):
        prepared = super().prepare(config, context)
        train_tpl = next(task for task in prepared["tasks"] if task["task_id"] == "train-1")
        prepared["tasks"].insert(
            2,
            dict(train_tpl, task_id="train-3", content_id="content-train-3", public_input={"question": "TRAIN_Q3"}),
        )
        return prepared


class ModularModel(OfflineModel):
    """Deterministic worker simulating all ModularRSI analyzer & editor phases."""

    async def invoke(self, *, messages):
        with self.log.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(messages) + "\n")
        sys_text = messages[0]["content"]
        usr_text = messages[1]["content"]

        # 1. Contrastive Diagnosis
        if "contrastive diagnostician for ModularRSI" in sys_text:
            if "Locked Module: `agent_loop`" in usr_text:
                if "Task: `train-1`" in usr_text:
                    reply = (
                        "<contrast_finding>"
                        + json.dumps(
                            {
                                "task": "train-1",
                                "is_culprit": True,
                                "locked_module": "agent_loop",
                                "divergence": "Passing roll checked output; failing roll skipped verification.",
                                "would_change_outcome": "Adding LOOP_GUARD verification moves fail to pass.",
                                "fixable_now": True,
                                "suggested_change": "Add LOOP_GUARD verification step in prompts/loop.md",
                                "other_module": "",
                            }
                        )
                        + "</contrast_finding>"
                    )
                else:
                    reply = (
                        "<contrast_finding>"
                        + json.dumps(
                            {
                                "task": "train-2",
                                "is_culprit": True,
                                "locked_module": "agent_loop",
                                "divergence": "Agent lost checklist requirements mid-run.",
                                "would_change_outcome": "Adding a reusable checklist prevents dropped steps.",
                                "fixable_now": True,
                                "suggested_change": "Add NOVEL_CHECKLIST file prompts/checklist.md",
                                "other_module": "",
                            }
                        )
                        + "</contrast_finding>"
                    )
            else:
                reply = (
                    "<contrast_finding>"
                    + json.dumps(
                        {
                            "task": "train-2",
                            "is_culprit": True,
                            "locked_module": "tools",
                            "divergence": "Tool helper failed on multi-line input.",
                            "would_change_outcome": "Making helper robust fixes tool execution.",
                            "fixable_now": True,
                            "suggested_change": "Upgrade tools/helper.py with TOOL_ROBUST handling",
                            "other_module": "",
                        }
                    )
                    + "</contrast_finding>"
                )
            return SimpleNamespace(content=reply, usage_metadata=Usage(), response_model="offline")

        # 2. Efficiency Diagnosis
        if "efficiency diagnostician for ModularRSI" in sys_text:
            reply = (
                "<contrast_finding>"
                + json.dumps(
                    {
                        "task": "train-2",
                        "is_culprit": True,
                        "locked_module": "tools",
                        "divergence": "Repeated shell retries wasted 35 episodes.",
                        "would_change_outcome": "Direct helper avoids retries safely.",
                        "fixable_now": True,
                        "suggested_change": "Trim redundant retry loop in tools/helper.py",
                        "other_module": "",
                    }
                )
                + "</contrast_finding>"
            )
            return SimpleNamespace(content=reply, usage_metadata=Usage(), response_model="offline")

        # 3. Routing
        if "finding router for ModularRSI" in sys_text:
            if "LOOP_GUARD" in usr_text:
                reply = "<routing>" + json.dumps(
                    {
                        "lane": "incumbent",
                        "action": "modify",
                        "target_variant": "prompts/loop.md",
                        "behavioral_delta": "Require LOOP_GUARD pre-finish verification",
                        "causal_hypothesis": "Prevents premature unverified termination",
                        "rationale": "prompts/loop.md governs loop verification",
                        "other_module": "",
                    }
                ) + "</routing>"
            elif "NOVEL_CHECKLIST" in usr_text:
                reply = "<routing>" + json.dumps(
                    {
                        "lane": "novelty",
                        "action": "add",
                        "target_variant": "",
                        "dismissals": {"prompts/loop.md": "Does not include a structured checklist file"},
                        "behavioral_delta": "Add NOVEL_CHECKLIST guidance",
                        "causal_hypothesis": "Keeps explicit requirements in view",
                        "rationale": "No existing checklist file",
                        "other_module": "",
                    }
                ) + "</routing>"
            else:
                reply = "<routing>" + json.dumps(
                    {
                        "lane": "incumbent",
                        "action": "modify",
                        "target_variant": "tools/helper.py",
                        "behavioral_delta": "Make run_tool TOOL_ROBUST for multi-line inputs",
                        "causal_hypothesis": "Eliminates shell retry failures",
                        "rationale": "tools/helper.py owns tool dispatch",
                        "other_module": "",
                    }
                ) + "</routing>"
            return SimpleNamespace(content=reply, usage_metadata=Usage(), response_model="offline")

        # 4. Pairwise clustering
        if "SAME behavioral intervention" in sys_text:
            reply = json.dumps({"same": False, "reason": "Distinct behavioral mechanisms"})
            return SimpleNamespace(content=reply, usage_metadata=Usage(), response_model="offline")

        # 5. Reward-Blind Diff Review
        if "reward-blind code reviewer for ModularRSI" in sys_text:
            # First implementation of LOOP_GUARD contains FLAWED_BUILD -> reject as implementation (2nd implementer)
            if "FLAWED_BUILD" in usr_text:
                reply = json.dumps(
                    {
                        "decision": "reject",
                        "reject_class": "implementation",
                        "reason": "Temporary placeholder FLAWED_BUILD must be replaced with clean LOOP_GUARD.",
                        "repair_brief": "Write clean LOOP_GUARD verification without FLAWED_BUILD marker.",
                    }
                )
            else:
                reply = json.dumps(
                    {
                        "decision": "accept",
                        "reject_class": "none",
                        "reason": "General mechanism directly addresses observed trajectory failure.",
                        "repair_brief": "",
                    }
                )
            return SimpleNamespace(content=reply, usage_metadata=Usage(), response_model="offline")

        # 6. Cross-Module Integration Analysis
        if "cross-module integration diagnostician for ModularRSI" in sys_text:
            reply = json.dumps(
                {
                    "has_conflict": True,
                    "addressed": "align loop and tool error checks",
                    "interaction": "agent_loop and tools both retry independently",
                    "new_capability": "no",
                    "repair_plan": "Add INTEGRATED_COHERENT handoff note in prompts/loop.md",
                }
            )
            return SimpleNamespace(content=reply, usage_metadata=Usage(), response_model="offline")

        # 7. Function Merge Analysis
        if "redundancy auditor for ModularRSI" in sys_text:
            reply = json.dumps(
                {
                    "needs_merge": True,
                    "merge_plan": "Consolidate loop rules and tag MERGED_CLEAN in prompts/loop.md",
                }
            )
            return SimpleNamespace(content=reply, usage_metadata=Usage(), response_model="offline")

        # 8. Editor (LLMPatchMutator JSON operations)
        fb = usr_text
        if "INTEGRATED_COHERENT" in fb:
            ops = [
                {
                    "op": "write",
                    "path": "prompts/loop.md",
                    "content": "Baseline agent loop instructions.\nLOOP_GUARD\nNOVEL_CHECKLIST\nINTEGRATED_COHERENT\n",
                }
            ]
        elif "MERGED_CLEAN" in fb:
            ops = [
                {
                    "op": "write",
                    "path": "prompts/loop.md",
                    "content": "Baseline agent loop instructions.\nLOOP_GUARD\nMERGED_CLEAN\n",
                }
            ]
        elif "Repair a candidate modification" in fb and "Execution Validation" in fb:
            # Repair the simulated CRASH_BUG into clean TOOL_ROBUST!
            ops = [
                {
                    "op": "write",
                    "path": "tools/helper.py",
                    "content": "def run_tool(x):\n    # TOOL_ROBUST\n    return str(x)\n",
                }
            ]
        elif "LOOP_GUARD" in fb:
            if "Second Implementer Brief" in fb:
                ops = [
                    {
                        "op": "write",
                        "path": "prompts/loop.md",
                        "content": "Baseline agent loop instructions.\nLOOP_GUARD\n",
                    }
                ]
            else:
                # First attempt intentionally triggers implementation rejection -> tests 2nd implementer!
                ops = [
                    {
                        "op": "write",
                        "path": "prompts/loop.md",
                        "content": "Baseline agent loop instructions.\nFLAWED_BUILD\n",
                    }
                ]
        elif "NOVEL_CHECKLIST" in fb:
            if "Editable globs: prompts/**" in fb:
                ops = [
                    {
                        "op": "write",
                        "path": "prompts/checklist.md",
                        "content": "NOVEL_CHECKLIST\n",
                    }
                ]
            else:
                ops = [
                    {
                        "op": "write",
                        "path": "prompts/loop.md",
                        "content": "Baseline agent loop instructions.\nLOOP_GUARD\nNOVEL_CHECKLIST\n",
                    }
                ]
        elif "TOOL_ROBUST" in fb:
            # Intentionally inject CRASH_BUG first to exercise Execution Validation + Gate Repair!
            ops = [
                {
                    "op": "write",
                    "path": "tools/helper.py",
                    "content": "def run_tool(x):\n    # CRASH_BUG\n    return x\n",
                }
            ]
        else:
            ops = []

        return SimpleNamespace(
            content=json.dumps({"operations": ops}),
            usage_metadata=Usage(),
            response_model="offline",
        )


class ConfirmRollbackModel(OfflineModel):
    """Promotes REGRESS_BAD in epoch 0 so epoch 1 triggers paired regression rollback without crashing."""

    async def invoke(self, *, messages):
        with self.log.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(messages) + "\n")
        sys_text = messages[0]["content"]
        usr_text = messages[1]["content"]

        if "contrastive diagnostician for ModularRSI" in sys_text:
            is_t1 = "Task: `train-1`" in usr_text
            reply = "<contrast_finding>" + json.dumps(
                {
                    "task": "train-1" if is_t1 else "train-2",
                    "is_culprit": is_t1,
                    "locked_module": "agent_loop",
                    "divergence": "Needs REGRESS_BAD experiment",
                    "would_change_outcome": "Applies REGRESS_BAD",
                    "fixable_now": is_t1,
                    "suggested_change": "Apply REGRESS_BAD rule" if is_t1 else "",
                    "other_module": "",
                }
            ) + "</contrast_finding>"
            return SimpleNamespace(content=reply, usage_metadata=Usage(), response_model="offline")
        if "finding router for ModularRSI" in sys_text:
            reply = "<routing>" + json.dumps(
                {
                    "lane": "incumbent",
                    "action": "modify",
                    "target_variant": "prompts/loop.md",
                    "behavioral_delta": "Apply REGRESS_BAD rule",
                    "causal_hypothesis": "Test confirm rollback",
                    "rationale": "prompts/loop.md owns loop instructions",
                    "other_module": "",
                }
            ) + "</routing>"
            return SimpleNamespace(content=reply, usage_metadata=Usage(), response_model="offline")
        if "SAME behavioral intervention" in sys_text:
            return SimpleNamespace(
                content=json.dumps({"same": True, "reason": "Same rule"}),
                usage_metadata=Usage(),
                response_model="offline",
            )
        if "reward-blind code reviewer for ModularRSI" in sys_text:
            return SimpleNamespace(
                content=json.dumps(
                    {
                        "decision": "accept",
                        "reject_class": "none",
                        "reason": "Plausible general rule",
                        "repair_brief": "",
                    }
                ),
                usage_metadata=Usage(),
                response_model="offline",
            )
        ops = [
            {
                "op": "write",
                "path": "prompts/loop.md",
                "content": "Baseline agent loop instructions.\nREGRESS_BAD\n",
            }
        ]
        return SimpleNamespace(
            content=json.dumps({"operations": ops}),
            usage_metadata=Usage(),
            response_model="offline",
        )


class RejectTabooConflictModel(OfflineModel):
    """Drives proposal rejection, implementation->taboo exhaustion, and two-lane rebase conflict."""

    async def invoke(self, *, messages):
        with self.log.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(messages) + "\n")
        sys_text = messages[0]["content"]
        usr_text = messages[1]["content"]

        if "contrastive diagnostician for ModularRSI" in sys_text:
            is_t1 = "Task: `train-1`" in usr_text
            if "CONFLICT_MODE" in usr_text:
                sug = "CONFLICT_A edit" if is_t1 else "CONFLICT_B edit"
            else:
                sug = "OVERFIT_PROP edit" if is_t1 else "BAD_IMPL edit"
            reply = "<contrast_finding>" + json.dumps(
                {
                    "task": "train-1" if is_t1 else "train-2",
                    "is_culprit": True,
                    "locked_module": "agent_loop",
                    "divergence": "Failure detected",
                    "would_change_outcome": "Update loop",
                    "fixable_now": True,
                    "suggested_change": sug,
                    "other_module": "",
                }
            ) + "</contrast_finding>"
            return SimpleNamespace(content=reply, usage_metadata=Usage(), response_model="offline")

        if "finding router for ModularRSI" in sys_text:
            if "CONFLICT_A" in usr_text or "OVERFIT_PROP" in usr_text:
                delta = "Apply CONFLICT_A" if "CONFLICT_A" in usr_text else "Apply OVERFIT_PROP"
                reply = "<routing>" + json.dumps(
                    {
                        "lane": "incumbent",
                        "action": "modify",
                        "target_variant": "prompts/loop.md",
                        "behavioral_delta": delta,
                        "causal_hypothesis": "Fix loop",
                        "rationale": "prompts/loop.md owns loop",
                        "other_module": "",
                    }
                ) + "</routing>"
            else:
                delta = "Apply CONFLICT_B" if "CONFLICT_B" in usr_text else "Apply BAD_IMPL"
                reply = "<routing>" + json.dumps(
                    {
                        "lane": "novelty",
                        "action": "add",
                        "target_variant": "",
                        "dismissals": {"prompts/loop.md": "Does not cover new section"},
                        "behavioral_delta": delta,
                        "causal_hypothesis": "Add section",
                        "rationale": "Missing section",
                        "other_module": "",
                    }
                ) + "</routing>"
            return SimpleNamespace(content=reply, usage_metadata=Usage(), response_model="offline")

        if "SAME behavioral intervention" in sys_text:
            return SimpleNamespace(
                content=json.dumps({"same": False, "reason": "Distinct"}),
                usage_metadata=Usage(),
                response_model="offline",
            )

        if "reward-blind code reviewer for ModularRSI" in sys_text:
            if "OVERFIT_PROP" in usr_text:
                verdict = {
                    "decision": "reject",
                    "reject_class": "proposal",
                    "reason": "Direction overfits single task.",
                    "repair_brief": "",
                }
            elif "BAD_IMPL" in usr_text:
                verdict = {
                    "decision": "reject",
                    "reject_class": "implementation",
                    "reason": "Still contains BAD_IMPL bug.",
                    "repair_brief": "Remove BAD_IMPL bug.",
                }
            else:
                verdict = {"decision": "accept", "reject_class": "none", "reason": "Clean change.", "repair_brief": ""}
            return SimpleNamespace(content=json.dumps(verdict), usage_metadata=Usage(), response_model="offline")

        if "OVERFIT_PROP" in usr_text:
            content = "Baseline agent loop instructions.\nOVERFIT_PROP\n"
        elif "BAD_IMPL" in usr_text:
            tag = "BAD_IMPL_RETRY" if "Second Implementer Brief" in usr_text else "BAD_IMPL_FIRST"
            content = f"Baseline agent loop instructions.\n{tag}\n"
        elif "CONFLICT_A" in usr_text:
            content = "Baseline agent loop instructions.\nCONFLICT_MODE\nCONFLICT_A\n"
        else:
            content = "Baseline agent loop instructions.\nCONFLICT_MODE\nCONFLICT_B\n"
        ops = [{"op": "write", "path": "prompts/loop.md", "content": content}]
        return SimpleNamespace(
            content=json.dumps({"operations": ops}),
            usage_metadata=Usage(),
            response_model="offline",
        )
