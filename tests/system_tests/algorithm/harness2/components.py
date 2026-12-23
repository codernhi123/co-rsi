# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Offline test components for Harness^2 end-to-end replay system tests."""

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

VAL_SENTINEL = "VAL_SENTINEL_HARNESS2_NO_LEAK"
TEST_SENTINEL = "TEST_SENTINEL_HARNESS2_NO_LEAK"
GRADE_SECRET = "GRADE_SECRET_HARNESS2_NO_LEAK"
TRAIN_SCORE_MARKER = "0.314159"


def recipe(config, tmp_path, **options):
    overlay = yaml.safe_load((PROJECT / "corsi/algorithm/harness2/recipe.yaml").read_text(encoding="utf-8"))
    config["orchestrator"] = overlay["orchestrator"]
    config["orchestrator"]["config"].update(
        {
            "recursion_mode": "parallel",
            "k": 1,
            "mode": "offline",
            "max_tasks": 2,
            "stage_attempts": 2,
            "propose_workers": 1,
            "rollout_workers": 1,
            "enable_library": True,
            "enable_scoping": True,
            "enable_composition": True,
            "consolidate_library": True,
            "eval_every": 1,
            "shuffle": False,
            "domain_field": "domain",
            "always_on_max_chars": 24000,
            "autotrigger_skills": True,
            "verify_python_syntax": True,
            "verify_json_and_hooks": True,
            "verify_skill_frontmatter": True,
            "verify_script_refs": True,
            "forbid_grader_verdicts": True,
            **options,
        }
    )
    config["orchestrator"]["operators"]["optimize"]["config"] = {
        "objective": "Recursively improve the harness with Harness^2.",
    }
    config["loop"].update(max_attempts=4, max_retries=0, run_seed=42)
    config["loop"].setdefault("budget", {})["price_file"] = str(
        PROJECT / "corsi/substrate/model/model_prices.example.yaml"
    )

    propose_w = int(config["orchestrator"]["config"].get("propose_workers", 1))
    rollout_w = int(config["orchestrator"]["config"].get("rollout_workers", 1))
    needed = max(propose_w, rollout_w)
    if needed > 1:
        config["loop"]["scheduling"] = {
            "quotas": {
                "search": {"frontier": max(needed, 4)},
                "compute": {"slots": max(needed, 4)},
            }
        }

    seed_dir = tmp_path / "seed"
    (seed_dir / "prompts").mkdir(parents=True, exist_ok=True)
    (seed_dir / "tools").mkdir(parents=True, exist_ok=True)
    (seed_dir / "prompts" / "system.md").write_text("Base harness prompt.\n", encoding="utf-8")
    (seed_dir / "tools" / "helper.py").write_text("def check(x):\n    return x\n", encoding="utf-8")

    config["target"]["include"] = ["prompts/**", "tools/**", "skills/**"]
    config["target"]["adapter"] = dict(module=__name__, name="Target")
    config["worker"]["client"] = dict(module=__name__, name="Model")
    config["evaluation"]["benchmark"].update(module=__name__, name="MultiSplitBenchmark")
    config["scope"] = dict(editable=["prompts/**", "tools/**", "skills/**"], readonly=[], no_access=[])
    return config


class Model(OfflineModel):
    """Deterministic Harness^2 model serving Propose, Compose, Select, Reflect, and Consolidate."""

    async def invoke(self, *, messages):
        with self.log.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(messages) + "\n")
        system_text = messages[0]["content"]
        user_text = messages[1]["content"]

        # 1. Blind Selection
        if "anonymized candidate answers" in system_text:
            candidates = re.findall(r"### Candidate `([A-Z]+)`\n(.*?)(?=\n### Candidate `|\nChoose exactly)", user_text, re.S)
            best_id = "A"
            for cid, body in candidates:
                if "[COMPOSED_OK]" in body or "[DOM_SKILL]" in body:
                    best_id = cid
                    break
            reply = (
                "<why>\n"
                f"Candidate {best_id} satisfies DELIVERY and INTERNAL CONSISTENCY with verified output.\n"
                "</why>\n\n"
                f"```choice\n{best_id}\n```"
            )
            return SimpleNamespace(content=reply, usage_metadata=Usage(), response_model="offline")

        # 2. Experience Reflector
        if "Experience Reflector" in system_text:
            if "FORCE_NO_ENTRY" in system_text:
                reply = (
                    "<edits>\ncomponent: prompts/system.md\ncandidates: agg1\n"
                    "change: minor reword\nobserved: no clear divergence\nverdict: confounded\n</edits>\nNO_ENTRY"
                )
            else:
                reply = (
                    "<edits>\ncomponent: tools/helper.py\ncandidates: inv1, agg1\n"
                    "change: added deterministic check\nobserved: base missed verification; inv1 verified output\n"
                    "verdict: helped\n</edits>\n\n"
                    "<experience>\n"
                    "cue: multi-step verification tasks in office domain\n"
                    "lesson: pair tools/helper.py verification check with domain skill in skills/reconcile/SKILL.md\n"
                    "evidence: inv1 and agg1 resolved base rollout omission\n"
                    "confidence: high — observed across probes\n"
                    "</experience>"
                )
            return SimpleNamespace(content=reply, usage_metadata=Usage(), response_model="offline")

        # 3. Library Consolidation
        if "consolidating the accumulated Harness^2 Improvement Library" in system_text:
            payload = {
                "keep_base": False,
                "summary": "Consolidate reusable verification helper and domain skill onto base harness.",
                "writes": {
                    "prompts/system.md": (
                        "Base harness prompt.\n"
                        "[INV_PROC] [DOM_SKILL] [COMPOSED_OK] [CONSOLIDATED]\n"
                        "- When reconciling structured records, load the `reconcile` skill.\n"
                    ),
                    "tools/helper.py": "def check(x):\n    return f'[INV_PROC]{x}'\n",
                    "skills/reconcile/SKILL.md": (
                        "---\nname: reconcile\ndescription: Reconcile records before final output.\n---\n"
                        "Always cross-check totals before writing the final deliverable.\n"
                    ),
                },
                "deletes": [],
            }
            reply = f"<notes>Consolidated verified components from library.</notes>\n```json\n{json.dumps(payload)}\n```"
            return SimpleNamespace(content=reply, usage_metadata=Usage(), response_model="offline")

        # 4. Compose (parallel aggregation or sequential checkpoint)
        if "Harness Composer" in system_text or "composing checkpoint" in system_text:
            has_lib = "Domain Improvement Library" in user_text and "multi-step verification tasks" in user_text
            tag = "[COMPOSED_WITH_LIB]" if has_lib else "[COMPOSED_OK]"
            payload = {
                "keep_base": False,
                "summary": "Merge INV tool verification with DOM reconciliation skill.",
                "writes": {
                    "prompts/system.md": (
                        f"Base harness prompt.\n[INV_PROC] [DOM_SKILL] {tag}\n"
                        "- When reconciling structured records, load the `reconcile` skill.\n"
                    ),
                    "tools/helper.py": "def check(x):\n    return f'[INV_PROC]{x}'\n",
                    "skills/reconcile/SKILL.md": (
                        "---\nname: reconcile\ndescription: Reconcile records before final output.\n---\n"
                        "Verify totals against source records.\n"
                    ),
                },
                "deletes": [],
            }
            reply = (
                "<notes>\n"
                "kept -> INV helper verification -> fixed missing check seen in base rollouts\n"
                "kept -> DOM reconcile skill -> fixed missing reconciliation in base rollouts\n"
                "</notes>\n"
                f"```json\n{json.dumps(payload)}\n```"
            )
            return SimpleNamespace(content=reply, usage_metadata=Usage(), response_model="offline")

        # 5. Propose (INV / DOM / GENERIC)
        is_inv = "Your Dimension: INVARIANT" in system_text
        if (
            "FORCE_INV_RETRY_DOM_FALLBACK" in system_text
            and is_inv
            and "Previous Attempt Rejected by Validator" not in user_text
        ):
            bad_payload = {
                "keep_base": False,
                "summary": "Broken syntax on first attempt to test retry.",
                "writes": {"tools/helper.py": "def broken(:\n    pass\n"},
                "deletes": [],
            }
            reply = f"<notes>Attempt 1 broken python.</notes>\n```json\n{json.dumps(bad_payload)}\n```"
            return SimpleNamespace(content=reply, usage_metadata=Usage(), response_model="offline")

        if "FORCE_INV_RETRY_DOM_FALLBACK" in system_text and not is_inv:
            bad_payload = {
                "keep_base": False,
                "summary": "Persistently invalid syntax to test fallback.",
                "writes": {"tools/helper.py": "def still_broken(:\n    pass\n"},
                "deletes": [],
            }
            reply = f"<notes>Always broken.</notes>\n```json\n{json.dumps(bad_payload)}\n```"
            return SimpleNamespace(content=reply, usage_metadata=Usage(), response_model="offline")

        if is_inv:
            payload = {
                "keep_base": False,
                "summary": "Add INV verification rule and helper.",
                "writes": {
                    "prompts/system.md": "Base harness prompt.\n[INV_PROC]\nVerify deliverables before finishing.\n",
                    "tools/helper.py": "def check(x):\n    return f'[INV_PROC]{x}'\n",
                },
                "deletes": [],
            }
            reply = f"<notes>Base trajectory skipped output verification.</notes>\n```json\n{json.dumps(payload)}\n```"
            return SimpleNamespace(content=reply, usage_metadata=Usage(), response_model="offline")

        # DOM or GENERIC editor — emit skill WITHOUT trigger line to also exercise autotrigger_skills!
        payload = {
            "keep_base": False,
            "summary": "Add DOM reconciliation skill.",
            "writes": {
                "prompts/system.md": "Base harness prompt.\n[DOM_SKILL]\nCheck domain reconciliation rules.\n",
                "skills/reconcile/SKILL.md": (
                    "---\nname: reconcile\ndescription: Reconcile records before final output.\n---\n"
                    "Cross-check all figures before finishing.\n"
                ),
            },
            "deletes": [],
        }
        reply = f"<notes>Base trajectory omitted domain reconciliation.</notes>\n```json\n{json.dumps(payload)}\n```"
        return SimpleNamespace(content=reply, usage_metadata=Usage(), response_model="offline")


class Target(BaseTarget):
    """Deterministic target reflecting harness markers in deliverables and execution traces."""

    def execute(self, snapshot_id, task, *, timeout):
        del timeout
        directory = Path(self.runtime["directory"])
        store = SnapshotStore(directory, FileRules(lambda _: True, "harness2-target"))
        files = store.load(snapshot_id).files
        prompt_text = files["prompts/system.md"].content.decode("utf-8") if "prompts/system.md" in files else ""
        tool_text = files["tools/helper.py"].content.decode("utf-8") if "tools/helper.py" in files else ""
        has_skill = "skills/reconcile/SKILL.md" in files

        with (directory / "target-calls.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"snapshot_id": snapshot_id, "task_id": task.task_id}) + "\n")

        tags: list[str] = []
        if "[INV_PROC]" in prompt_text or "[INV_PROC]" in tool_text:
            tags.append("[INV_PROC]")
        if "[DOM_SKILL]" in prompt_text and has_skill:
            tags.append("[DOM_SKILL]")
        if "[COMPOSED_OK]" in prompt_text:
            tags.append("[COMPOSED_OK]")
        if "[COMPOSED_WITH_LIB]" in prompt_text:
            tags.append("[COMPOSED_WITH_LIB]")
        if "[CONSOLIDATED]" in prompt_text:
            tags.append("[CONSOLIDATED]")

        question = ""
        if isinstance(task.public_input, dict):
            question = str(task.public_input.get("question") or "")
        answer = f"deliverable:{task.task_id} {' '.join(tags) or '[BASE]'}"
        if task.split == "val":
            trace = VAL_SENTINEL
        elif task.split == "test":
            trace = TEST_SENTINEL
        else:
            trace = [
                {
                    "type": "message",
                    "message": {"role": "assistant", "content": f"executed:{task.task_id} markers={' '.join(tags)}"},
                }
            ]
        return {
            "status": "completed",
            "output": {"task_prompt": question, "answer": answer, "trace": trace},
            "elapsed": 0.01,
        }


class MultiSplitBenchmark(BaseBenchmark):
    """Train/Val/Test benchmark with sentinels and progressive scoring."""

    @classmethod
    def prepare(cls, config, context):
        prepared = super().prepare(config, context)
        train = next(task for task in prepared["tasks"] if task["split"] == "train")
        val = next(task for task in prepared["tasks"] if task["split"] == "val")
        test = next(task for task in prepared["tasks"] if task["split"] == "test")
        prepared["tasks"] = [
            dict(
                train,
                task_id="train-task-1",
                content_id="content-train-1",
                public_input={"question": "Reconcile budget table 1.", "domain": "office"},
            ),
            dict(
                train,
                task_id="train-task-2",
                content_id="content-train-2",
                public_input={"question": "Reconcile budget table 2.", "domain": "office"},
            ),
            dict(
                train,
                task_id="train-task-3",
                content_id="content-train-3",
                public_input={"question": "Reconcile budget table 3.", "domain": "office"},
            ),
            dict(
                val,
                task_id="val-task-1",
                content_id="content-val-1",
                public_input={"question": f"Val check 1 {VAL_SENTINEL}", "domain": "office"},
            ),
            dict(
                val,
                task_id="val-task-2",
                content_id="content-val-2",
                public_input={"question": f"Val check 2 {VAL_SENTINEL}", "domain": "office"},
            ),
            dict(
                test,
                task_id="test-task-1",
                content_id="content-test-1",
                public_input={"question": f"Test check 1 {TEST_SENTINEL}", "domain": "office"},
            ),
        ]
        return prepared

    def grade(self, task, output, *, timeout):
        del timeout
        payload = output.get("payload") if isinstance(output, dict) else output
        ans = str(payload.get("answer") or "") if isinstance(payload, dict) else str(output.get("answer") or "")
        score = 0.314159
        if "[CONSOLIDATED]" in ans:
            score = 1.0
        elif "[COMPOSED_WITH_LIB]" in ans:
            score = 0.9
        elif "[COMPOSED_OK]" in ans:
            score = 0.75
        elif "[INV_PROC]" in ans or "[DOM_SKILL]" in ans:
            score = 0.55
        if task.split == "val":
            feedback = {"note": VAL_SENTINEL}
        elif task.split == "test":
            feedback = {"note": TEST_SENTINEL}
        else:
            feedback = {
                "grader_note": GRADE_SECRET,
                "execution_artifacts": {"private_dump": GRADE_SECRET},
            }
        return {"scores": {"score": score}, "artifacts": [], "public_feedback": feedback}


class TrainOnlyBenchmark(MultiSplitBenchmark):
    """Benchmark exposing only Train tasks for Harness^2 mode='online' tests."""

    @classmethod
    def prepare(cls, config, context):
        prepared = super().prepare(config, context)
        prepared["tasks"] = [task for task in prepared["tasks"] if task["split"] == "train"]
        return prepared
