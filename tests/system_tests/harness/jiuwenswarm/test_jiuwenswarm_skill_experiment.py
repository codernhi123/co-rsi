# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Real Task/Worker edits and evaluation loading Prompt, Skill and configuration."""

import json
import os
import re

import pytest
import yaml

from corsi.application.experiment_run import execute
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore
from tests.support.benchmarks.reference_answer import ReferenceAnswerBenchmark
from tests.support.liteagent_http import provider
from tests.support.synthetic_dataset import SyntheticDataset, install_synthetic_dataset
from tests.system_tests.harness.jiuwenswarm.jiuwenswarm_broker import jiuwenswarm_broker
from tests.unit_tests.run.experiment_configurations import configuration, write_single_config

pytestmark = [
    pytest.mark.skipif(
    not os.environ.get("CORSI_JIUWEN_TASK_IMAGE"),
    reason="Select an explicit native Skill Task image",
),
    pytest.mark.live_env,
]
SKILL_PATH = "skills/strict_output/SKILL.md"  # Seed fixture only; production scope comes from YAML.


TARGET_MODEL = "jiuwen-method-target"
WORKER_MODEL = "jiuwen-method-worker"
PRIVATE = (
    "VAL_QUESTION_",
    "TEST_QUESTION_",
    "GATE_PRIVATE_ANSWER_8b9a",
    "SEALED_PRIVATE_ANSWER_f8a2",
    "GATE_PRIVATE_FEEDBACK_2cf1",
    "SEALED_PRIVATE_FEEDBACK_784b",
    "GATE_QUESTION_",
    "SEALED_QUESTION_",
)


class SkillSelectionBenchmark(ReferenceAnswerBenchmark):
    def grade(self, task, output, *, timeout):
        result = super().grade(task, output, timeout=timeout)
        marker = {"val": PRIVATE[4], "test": PRIVATE[5]}.get(task.split, "TRAIN_PUBLIC_FEEDBACK")
        return dict(result, public_feedback=dict(marker=marker))


class SkillSelectionDataset(SyntheticDataset):
    def rows(self, split, count):
        rows = super().rows(split, count)
        if split in ("val", "test"):
            expected = PRIVATE[2] if split == "val" else PRIVATE[3]
            return [dict(row, expected=expected) for row in rows]
        return rows


def use_synthetic_skill_tasks(monkeypatch):
    """Keep public and private evidence distinct in the Skill handoff."""
    install_synthetic_dataset(
        monkeypatch,
        "searchqa",
        SkillSelectionDataset,
        module=__name__,
        scorer="SkillSelectionBenchmark",
    )


def tool(choice, name, args, index):
    choice.update(
        finish_reason="tool_calls",
        message=dict(
            role="assistant",
            content=None,
            tool_calls=[
                dict(
                    id="skill-" + str(index),
                    type="function",
                    function=dict(name=name, arguments=json.dumps(args)),
                )
            ],
        ),
    )


def test_native_task_reads_selected_prompt_skill_and_config(tmp_path, monkeypatch):
    image = os.environ["CORSI_JIUWEN_TASK_IMAGE"]
    environment = os.environ.get("CORSI_JIUWEN_ENVIRONMENT", "/opt/corsi-backends/jiuwenswarm")
    prompt_marker = "PUBLIC_PROMPT_EDIT_32c19"
    skill_marker = "PUBLIC_SKILL_EDIT_285a1"
    replacements = {
        "prompts/system.md": "Use reusable supplied-context reasoning. " + prompt_marker,
        SKILL_PATH: "---\nname: strict_output\ndescription:"
        " Read the answer format Skill.\n---\nUse " + skill_marker + " reusable formatting.\n",
        "agent.yaml": yaml.safe_dump(
            dict(
                mode="agent.work.normal",
                tools=["read_file"],
                skills=["strict_output"],
                prompts=dict(system="prompts/system.md"),
            )
        ),
    }
    task_options = dict(container_image=image, max_tokens=256, max_turns=3, max_calls=10, timeout=120)
    common = dict(
        agent=dict(
            environment=environment,
            target=task_options,
            worker=dict(max_tokens=4096, max_turns=1, max_calls=30, timeout=120, upstream_stream=True),
        ),
        benchmark=dict(config=dict(counts=dict(train=1, val=1, test=1))),
        loop=dict(stage_timeout=600, total_timeout=1800),
        evaluation=dict(execution_timeout=150, total_timeout=600, recovery=dict(max_retries=0)),
    )
    config = configuration(
        benchmark="searchqa",
        harness="jiuwenswarm",
        method="ahe",
        mode="evolution",
        dataset="sampled",
        overrides=common,
    )
    config["orchestrator"]["config"].update(use_debugger=True, debugger_max_tasks=1)
    config["loop"]["max_attempts"] = 1
    config["worker"].update(edit_max_turns=10, edit_timeout=120)
    path = tmp_path / "source.yaml"
    write_single_config(path, config)
    root = tmp_path / "source"
    calls = []
    workers = []

    def reply(response):
        request = calls[-1]
        text = json.dumps(request["messages"])
        choice = response["choices"][0]
        if request["model"] == WORKER_MODEL:
            workers.append(request)
            assert not any(canary in text for canary in PRIVATE)
            editing = request.get("tools") or any(m["role"] == "tool" for m in request["messages"])
            if editing:
                count = sum(m["role"] == "tool" for m in request["messages"])
                sequence = []
                for file_path, content in replacements.items():
                    sequence.append(("read_file", dict(path=file_path)))
                    sequence.append(("write_file", dict(path=file_path, content=content)))
                sequence.extend(("read_file", dict(path=file_path)) for file_path in replacements)
                if count < len(sequence):
                    name, args = sequence[count]
                    tool(choice, name, args, count)
                    return
                output = (
                    "<MANIFEST>"
                    + json.dumps(
                        dict(
                            failure_evidence=["train-0"],
                            root_cause="Train format unclear",
                            targeted_fix="Reusable instruction and Skill",
                            changes=[dict(path=p, fix_tasks=["train-0"], risk_tasks=[]) for p in replacements],
                        )
                    )
                    + "</MANIFEST>"
                )
            elif "[AHE: debug" in text:
                output = "Train evidence supports a reusable formatting correction."
            else:
                pytest.fail(f"Unexpected editor request: {text}")
            choice["message"]["content"] = output
            return
        assert request["model"] == TARGET_MODEL
        results = [m for m in request["messages"] if m["role"] == "tool"]
        if not results:
            paths = re.findall(r'(/[^\s`"<>]+/skills/strict_output/SKILL\.md)', text.replace("\\n", "\n"))
            assert paths, "Native Skill section must advertise the actual file path"
            tool(choice, "read_file", dict(file_path=paths[0]), 1)
            return
        success = prompt_marker in text and skill_marker in text
        choice["message"]["content"] = (
            (PRIVATE[2] if PRIVATE[0] in text else PRIVATE[3] if PRIVATE[1] in text else "42") if success else "wrong"
        )

    with (
        provider(host="0.0.0.0", transform=reply) as (llm, recorded),
        jiuwenswarm_broker(tmp_path, monkeypatch, llm, image=image, model_name=TARGET_MODEL, timeout=120) as scene,
    ):
        calls = recorded
        for name, value in dict(
            OPENAI_API_KEY=scene.llm["api_key"],
            OPENAI_BASE_URL=scene.llm["base_url"],
            MODEL_NAME=TARGET_MODEL,
            WORKER_MODEL_NAME=WORKER_MODEL,
        ).items():
            monkeypatch.setenv(name, value)
        with pytest.MonkeyPatch.context() as source_patch:
            use_synthetic_skill_tasks(source_patch)
            prepared, code = execute(root, config=path, offline=True, prepare_only=True)
            assert code == 0 and prepared["model_calls"] == 0 and not calls
            result, code = execute(root, resume=True, offline=True, audit_final=True)
            errors = []
            for fact_path in (root / "run/evaluations").rglob("*.json"):
                fact = json.loads(fact_path.read_bytes())
                if fact.get("kind") == "report":
                    for item in fact["report"]["items"]:
                        for record in item.get("calls", []):
                            if record.get("error"):
                                errors.append(
                                    dict(
                                        stage=record["stage"],
                                        error=record["error"],
                                        output_error=record.get("failure_facts", {}).get("output", {}).get("error"),
                                    )
                                )
            assert code == 0 and result["final_complete"] and result["metrics"]["correct"] == 1, errors
            report = json.loads((root / "reports/report.json").read_bytes())
            assert report["selected_version"] != report["root_id"]
            (final,) = [row for row in report["evaluations"] if row["split"] == "test"]
            assert final["complete"] and final["snapshot_id"] == report["selected_version"]
            store = SnapshotStore(root / "run", FileRules(lambda _: True, "test"), create=False)
            selected = store.load(report["selected_version"]).files
            initial = store.load(report["root_id"]).files
            assert {name for name in set(initial) | set(selected) if initial.get(name) != selected.get(name)} == set(
                replacements
            )
            assert all(selected[p].content == text.encode() for p, text in replacements.items())
            before = len(calls)
            restored, code = execute(root, resume=True, offline=True, audit_final=True)
            assert code == 0 and restored["usage"] == result["usage"] and len(calls) == before
        assert workers and any("TRAIN_QUESTION_" in json.dumps(r["messages"]) for r in workers)
        recipe = yaml.safe_load((root / "input/recipe.yaml").read_text())
        from corsi.contracts.models import ScopeSpec
        from corsi.substrate.storage.scope_guard import ScopeGuard

        scope = ScopeGuard(
            ScopeSpec(
                recipe["scope"]["editable"],
                recipe["scope"]["readonly"],
                recipe["scope"]["no_access"],
            )
        )
        assert all(scope.resolve(p) == "editable" for p in replacements)
        assert scope.resolve("config/config.yaml") == "no_access"
