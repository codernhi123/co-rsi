# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Prepare a tiny offline SkillAdam SearchQA Recipe for smoke and system tests."""

from __future__ import annotations

import argparse
import json
import shutil
from pathlib import Path
from types import SimpleNamespace

import yaml

from corsi.adapters.benchmark.searchqa.data import PREFIX, SEPARATOR, build_local, write_local_dataset
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore
from tests.fixtures.hgm_searchqa_smoke import prepare as prepare_searchqa
from tests.support.recipe_components import OfflineModel, Usage
from tests.support.recipe_components import Target as BaseTarget

SKILL = "skills/searchqa/SKILL.md"


class Target(BaseTarget):
    def execute(self, snapshot_id, task, *, timeout):
        store = SnapshotStore(Path(self.runtime.get("directory")), FileRules(lambda _: True, "skilladam-smoke"))
        content = store.load(snapshot_id).files.get(SKILL).content
        answer = "42" if b"Read the context" in content or task.task_id == "train-0" else "incorrect"
        return dict(status="completed", answer=answer, output=None, elapsed=0.0)


class Worker(OfflineModel):
    async def invoke(self, *, messages):
        with self.log.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(messages) + "\n")
        system = messages[0].get("content", "")
        user = messages[-1].get("content", "")

        if "authoring reusable execution skills" in system:
            # Stage 0 cold-start skill generation (first attempt intentionally triggers word/section check if requested)
            content = json.dumps(
                {
                    "metadata_json": {
                        "name": "solving-searchqa-tasks",
                        "description": "Reads context snippets carefully before answering factual QA questions.",
                        "when_to_use": [
                            "The user provides search snippets and asks a short factual question",
                            "Answers must match facts stated directly in the context",
                        ],
                    },
                    "skill_body_md": "## Workflow\n1. Answer briefly.\n\n## Error Avoidance\n- Avoid guessing.",
                }
            )
        elif "skill refinement agent" in system:
            if "Trajectory 1: train-0" in user or "Trajectory 2: train-0" in user:
                content = json.dumps(
                    {
                        "reasoning": "Trajectory 2 missed the answer because context was ignored.",
                        "patch": self._patch("Answer briefly.", "Read the context."),
                    }
                )
            elif "Trajectory 1: train-2" in user or "Trajectory 2: train-2" in user:
                content = json.dumps(
                    {
                        "reasoning": "Test regression patch that should be rejected by paired gate.",
                        "patch": self._patch("Read the context.", "Ignore the context."),
                    }
                )
            else:
                content = json.dumps({"reasoning": "Bad patch test.", "patch": "invalid patch"})
        else:
            content = json.dumps(
                [
                    {
                        "action": "report_problem",
                        "label": "context",
                        "description": "Agent ignored supplied context.",
                        "evidence": "Observed on Train batch.",
                        "failure_type": "rule_missing",
                        "inherited_from_iteration": True,
                    },
                    {
                        "action": "record_attempt",
                        "label": "context",
                        "approach": "Read supplied context",
                        "problem_addressed": True,
                    },
                ]
            )
        return SimpleNamespace(content=content, usage_metadata=Usage(), response_model="offline")

    @staticmethod
    def _patch(before: str, after: str) -> str:
        return f"--- a/{SKILL}\n+++ b/{SKILL}\n@@ -1 +1 @@\n-{before}\n+{after}"


class Stage0AndRetryWorker(OfflineModel):
    """Exercises Stage 0 repair retry, empty patch no-op, patch failure diagnostics retry, and disobedience."""

    async def invoke(self, *, messages):
        call_idx = 0
        if self.log.exists():
            call_idx = len(self.log.read_text(encoding="utf-8").splitlines())
        with self.log.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(messages) + "\n")
        system = messages[0].get("content", "")
        user = messages[-1].get("content", "")

        if "authoring reusable execution skills" in system:
            if "Previous Draft Validation Error" not in user:
                # Attempt 0: missing Error Avoidance section -> triggers Stage 0 validation repair!
                content = json.dumps(
                    {
                        "metadata_json": {
                            "name": "solving-searchqa",
                            "description": "Solves SearchQA queries.",
                            "when_to_use": ["User asks factual QA", "Context snippets are supplied"],
                        },
                        "skill_body_md": "## Workflow\n1. Answer briefly.",
                    }
                )
            else:
                # Attempt 1: valid Stage 0 skill!
                content = json.dumps(
                    {
                        "metadata_json": {
                            "name": "solving-searchqa",
                            "description": "Solves SearchQA queries using context.",
                            "when_to_use": ["User asks factual QA", "Context snippets are supplied"],
                        },
                        "skill_body_md": "## Workflow\n1. Answer briefly.\n\n## Error Avoidance\n- Do not ignore context.",
                    }
                )
        elif "skill refinement agent" in system:
            if "Detailed hunk diagnostics:" not in user and call_idx <= 4:
                # First patch attempt: bad context line -> triggers diagnose_patch_failure retry!
                content = json.dumps(
                    {
                        "reasoning": "Initial attempt with wrong context.",
                        "patch": f"--- a/{SKILL}\n+++ b/{SKILL}\n@@ -1,2 +1,2 @@\n-Line that does not exist\n+Read the context.",
                    }
                )
            elif "Detailed hunk diagnostics:" in user:
                # Retry succeeds with inaccurate @@ header (located by context matching)!
                content = json.dumps(
                    {
                        "reasoning": "Fixed context line after diagnostics.",
                        "patch": (
                            "--- a/SKILL.md\n+++ b/SKILL.md\n"
                            "@@ -50,2 +50,2 @@\n"
                            " ## Workflow\n"
                            "-1. Answer briefly.\n"
                            "+1. Read the context before answering.\n"
                        ),
                    }
                )
            else:
                # Second iteration returns valid empty patch (no_change).
                content = json.dumps({"reasoning": "Skill already covers observed patterns.", "patch": ""})
        else:
            content = json.dumps(
                [
                    {
                        "action": "report_problem",
                        "label": "context-usage",
                        "description": "Context snippet skipped.",
                        "evidence": "Batch trajectory.",
                        "failure_type": "rule_missing",
                        "inherited_from_iteration": True,
                    },
                    {
                        "action": "record_attempt",
                        "label": "context-usage",
                        "approach": "Require reading context before answering.",
                        "problem_addressed": True,
                    },
                ]
            )
        return SimpleNamespace(content=content, usage_metadata=Usage(), response_model="offline")


def prepare(destination, *, rounds=1, extra_train_tasks=0, config_overrides=None, worker_name="Worker"):
    recipe = prepare_searchqa(destination)
    config = yaml.safe_load(recipe.read_text(encoding="utf-8"))
    total_train = max(rounds * 2, 2 + extra_train_tasks)
    if total_train > 2:
        _batch_data(destination, total_train)
        config["evaluation"]["benchmark"]["config"]["manifest"] = "batch-dataset/manifest.json"
    skill = destination / "seed" / SKILL
    skill.parent.mkdir(parents=True)
    skill.write_bytes(b"Answer briefly.\n")
    config.get("target").update(include=[SKILL], adapter=dict(module=__spec__.name, name="Target"))
    config.get("scope").update(editable=[SKILL])
    config.get("worker").update(client=dict(module=__spec__.name, name=worker_name))
    fragment = Path(__file__).resolve().parents[2] / "corsi/algorithm/skilladam/recipe.yaml"
    method = yaml.safe_load(fragment.read_text(encoding="utf-8")).get("orchestrator")
    method["config"].update(batch_size=2, min_iterations=1, max_iterations=rounds, patch_attempts=2)
    if config_overrides:
        method["config"].update(config_overrides)
    config["loop"]["max_attempts"] = rounds + (1 if method["config"].get("stage0_enabled") else 0)
    config.update(name="skilladam-searchqa-smoke", orchestrator=method)
    recipe.write_text(yaml.safe_dump(config), encoding="utf-8")
    return recipe


def _batch_data(destination, total_train):
    project = Path(__file__).resolve().parents[2]
    fixtures = project / "tests/fixtures/experiment-composition/datasets/local/searchqa"
    task_file = destination / "train-source.jsonl"
    shutil.copyfile(fixtures / "train.jsonl", task_file)
    with task_file.open("a", encoding="utf-8") as stream:
        for index in range(2, total_train):
            prompt = f"{PREFIX}The number is 42.{SEPARATOR}What is the number in example {index}?"
            print(json.dumps(dict(id=f"train-{index}", input=prompt, answers=["42"])), file=stream)
    sources = dict(train=task_file, val=fixtures / "val.jsonl", test=fixtures / "test.jsonl")
    manifest, payload = build_local(sources, "text_em_f1", cancelled=lambda: False)
    write_local_dataset(destination / "batch-dataset", manifest, payload)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path)
    parser.add_argument("--rounds", type=int, choices=(1, 3), default=1)
    args = parser.parse_args()
    print(prepare(args.destination.resolve(), rounds=args.rounds))
