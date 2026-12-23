"""Offline test components for Arbor runtime system tests."""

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


def recipe(config, tmp_path, **options):
    overlay = yaml.safe_load((PROJECT / "corsi/algorithm/arbor/recipe.yaml").read_text(encoding="utf-8"))
    config["orchestrator"] = overlay["orchestrator"]
    config["orchestrator"]["config"].update(
        {
            "max_cycles": 3,
            "max_tree_depth": 2,
            "branching_factor": 2,
            "max_workers": 1,
            "merge_threshold": 0.05,
            "merge_threshold_mode": "absolute",
            "skills_enabled": True,
            "enable_insight_propagation": True,
            "flat_tree_mode": False,
            "max_retries": 2,
            "smoke_eval_size": 0,
            "convergence_enabled": True,
            "convergence_min_experiments": 4,
            **options,
        }
    )
    config["orchestrator"]["operators"]["optimize"]["config"] = {
        "objective": "Improve SearchQA solving through Arbor Hypothesis-Tree Refinement.",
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

    seed = tmp_path / "seed" / "prompts" / "system.md"
    seed.parent.mkdir(parents=True, exist_ok=True)
    seed.write_text("Initial baseline system prompt.\n", encoding="utf-8")
    config["target"]["include"] = ["prompts/**"]
    config["target"]["adapter"] = dict(module=__name__, name="Target")
    config["worker"]["client"] = dict(module=__name__, name="Model")
    config["evaluation"]["benchmark"].update(module=__name__, name="MultiSplitBenchmark")
    config["scope"] = dict(editable=["prompts/**"], readonly=[], no_access=[])
    return config


class Model(OfflineModel):
    """Deterministic Coordinator + Executor offline model."""

    async def invoke(self, *, messages):
        with self.log.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(messages) + "\n")
        system_text = messages[0]["content"]
        user_text = messages[1]["content"]

        # 1. Coordinator PLAN
        if "persistent Research Coordinator in Arbor" in system_text and "STEP 1: OBSERVE" in user_text:
            if "Round: 1\n" in user_text:
                if "Flat tree ablation mode: True" in user_text:
                    reply = json.dumps(
                        {
                            "probe_block": {"first_principles": "Weak verification"},
                            "prune_nodes": [],
                            "add_nodes": [
                                {
                                    "temp_id": "f1",
                                    "parent_id": "ROOT",
                                    "mechanism": "Evidence verification",
                                    "hypothesis": "Verify facts before answering [GOOD_GENERAL]",
                                    "observable": "+0.40 Train",
                                    "conflicts": "none",
                                }
                            ],
                            "select_nodes": [{"node_id": "f1", "additional_context": "Add GOOD_GENERAL"}],
                            "should_stop": False,
                            "stop_reason": "",
                        }
                    )
                elif "Parallel dispatch slots this round (max_workers): 2" in user_text:
                    reply = json.dumps(
                        {
                            "probe_block": {"first_principles": "Parallel test"},
                            "prune_nodes": [],
                            "add_nodes": [
                                {"temp_id": "d1", "parent_id": "ROOT", "hypothesis": "Direction 1: Verification"},
                                {
                                    "temp_id": "l1",
                                    "parent_id": "d1",
                                    "hypothesis": (
                                        "Mechanism: No-op test [NO_CHANGE]\n"
                                        "Hypothesis: Test retry\nObservable: none\nConflicts: none"
                                    ),
                                },
                                {
                                    "temp_id": "l2",
                                    "parent_id": "d1",
                                    "hypothesis": (
                                        "Mechanism: Verified answer [GOOD_GENERAL]\n"
                                        "Hypothesis: General gain\nObservable: +0.40\nConflicts: none"
                                    ),
                                },
                            ],
                            "select_nodes": [
                                {"node_id": "l1", "additional_context": "NO_CHANGE"},
                                {"node_id": "l2", "additional_context": "GOOD_GENERAL"},
                            ],
                            "should_stop": False,
                            "stop_reason": "",
                        }
                    )
                else:
                    reply = json.dumps(
                        {
                            "probe_block": {
                                "first_principles": "Missing constraint verification",
                                "hidden_assumption": "Single pass suffices",
                                "elephant": "Near-miss answers",
                                "hamming": "yes",
                            },
                            "prune_nodes": [],
                            "add_nodes": [
                                {
                                    "temp_id": "d1",
                                    "parent_id": "ROOT",
                                    "hypothesis": "Direction 1: Constraint verification",
                                },
                                {
                                    "temp_id": "l1",
                                    "parent_id": "d1",
                                    "hypothesis": (
                                        "Mechanism: Explicit constraint verification [GOOD_GENERAL]\n"
                                        "Hypothesis: Checking constraints reduces near-miss errors\n"
                                        "Observable: Train +0.40\n"
                                        "Conflicts: none"
                                    ),
                                    "additional_context": "Add GOOD_GENERAL verification protocol.",
                                },
                            ],
                            "select_nodes": [{"node_id": "l1", "additional_context": "Add GOOD_GENERAL"}],
                            "should_stop": False,
                            "stop_reason": "",
                        }
                    )
            else:
                # Round 2: propose an overfit candidate (high Train, low Val)
                reply = json.dumps(
                    {
                        "probe_block": {"first_principles": "Test overfitting detection"},
                        "prune_nodes": [],
                        "add_nodes": [
                            {
                                "temp_id": "d2",
                                "parent_id": "ROOT",
                                "hypothesis": "Direction 2: Train-specific shortcut",
                            },
                            {
                                "temp_id": "l2",
                                "parent_id": "d2",
                                "hypothesis": (
                                    "Mechanism: Aggressive train heuristic [OVERFIT_DEV]\n"
                                    "Hypothesis: Over-optimize train patterns\n"
                                    "Observable: Train +0.20\n"
                                    "Conflicts: none"
                                ),
                                "additional_context": "Add OVERFIT_DEV heuristic.",
                            },
                        ],
                        "select_nodes": [{"node_id": "l2", "additional_context": "Add OVERFIT_DEV"}],
                        "should_stop": False,
                        "stop_reason": "",
                    }
                )

        # 2. Coordinator DISTILL
        elif "evidence distiller" in system_text:
            if "OVERFIT_DEV" in user_text:
                reply = json.dumps(
                    {
                        "result": "Train reached 0.95 via train-specific heuristic.",
                        "insight": "Train-specific shortcut raised train score but risks overfitting.",
                    }
                )
            else:
                reply = json.dumps(
                    {
                        "result": "Train improved from 0.20 to 0.80 after adding constraint verification.",
                        "insight": "Explicit constraint verification yields large generalizable gains.",
                    }
                )

        # 3. Coordinator PROPAGATE
        elif "research insight synthesizer" in system_text:
            reply = "Propagated lesson: explicit verification improves accuracy; avoid dev-only shortcuts."

        # 4. Coordinator DECIDE
        elif "executing Step 6 (DECIDE)" in system_text:
            if "REJECTED MERGE" in user_text:
                reply = json.dumps(
                    {
                        "prune_nodes": [
                            {"node_id": "2", "reason": "High Train / low Val indicates overfitting to Train."}
                        ],
                        "should_stop": True,
                        "stop_reason": "Converged on verified generalizable trunk.",
                    }
                )
            else:
                reply = json.dumps({"prune_nodes": [], "should_stop": False, "stop_reason": ""})

        # 5. Executor DirectLLMPatch
        else:
            if "NO_CHANGE" in user_text:
                reply = json.dumps({"operations": []})
            elif "OVERFIT_DEV" in user_text:
                reply = json.dumps(
                    {
                        "operations": [
                            {
                                "op": "write",
                                "path": "prompts/system.md",
                                "content": "Verified prompt with [GOOD_GENERAL] and [OVERFIT_DEV].\n",
                            }
                        ]
                    }
                )
            else:
                reply = json.dumps(
                    {
                        "operations": [
                            {
                                "op": "write",
                                "path": "prompts/system.md",
                                "content": "Verified prompt with [GOOD_GENERAL] constraint check.\n",
                            }
                        ]
                    }
                )

        return SimpleNamespace(content=reply, usage_metadata=Usage(), response_model="offline")


class Target(BaseTarget):
    """Deterministic Target separating generalizable gain from Train overfitting."""

    def execute(self, snapshot_id, task, *, timeout):
        directory = Path(self.runtime["directory"])
        store = SnapshotStore(directory, FileRules(lambda _: True, "arbor-test"))
        file_state = store.load(snapshot_id).files.get("prompts/system.md")
        raw = file_state.content if hasattr(file_state, "content") else (file_state or b"")
        prompt = raw.decode("utf-8")

        if "[OVERFIT_DEV]" in prompt:
            score = 0.95 if task.split == "train" else 0.40
        elif "[GOOD_GENERAL]" in prompt:
            score = 0.80 if task.split == "train" else 0.85
        else:
            score = 0.20 if task.split == "train" else 0.25

        with (directory / "target-calls.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(
                json.dumps({"snapshot": snapshot_id, "split": task.split, "task_id": task.task_id, "score": score})
                + "\n"
            )
        return {"status": "completed", "output": score, "elapsed": 0.01}


class MultiSplitBenchmark(BaseBenchmark):
    @classmethod
    def prepare(cls, config, context):
        prepared = super().prepare(config, context)
        train = next(task for task in prepared["tasks"] if task["split"] == "train")
        val = next(task for task in prepared["tasks"] if task["split"] == "val")
        prepared["tasks"].append(dict(train, task_id="train-2"))
        prepared["tasks"].append(dict(val, task_id="val-2"))
        return prepared
