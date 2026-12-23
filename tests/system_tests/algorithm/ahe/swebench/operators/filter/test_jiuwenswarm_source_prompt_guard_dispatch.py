# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Managed source-prompt probe routing through a Recipe."""

import pytest

from corsi.algorithm.ahe.swebench.operators.filter.jiuwenswarm_source_prompt_guard import (
    JiuwenSourcePromptGuard,
)
from corsi.kernel.assembly import create_run
from corsi.kernel.recipe import normalize_recipe
from corsi.report.reporting import read_report
from corsi.substrate.configuration import fields
from corsi.substrate.sandbox.gateways.chat import system_behavior_digest
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore
from tests.support.recipe_components import Benchmark, Target

PROMPT_BUILDER = "harness/prompt.py"

pytestmark = pytest.mark.replay_e2e


class PromptFixtureTarget(Target):
    def execute(self, snapshot_id, task, *, timeout):
        store = SnapshotStore(self.runtime["directory"], FileRules(lambda _: True, "test"))
        source = store.load(snapshot_id).files[PROMPT_BUILDER].content
        guidance = " Edit after inspection." if b"ACTIVE = True" in source else ""
        digest = system_behavior_digest([dict(role="system", content="Repair the issue." + guidance)])
        trace = [
            dict(type="model_usage", agent_id="trusted-gateway", request_audit=dict(system_behavior_sha256=digest))
        ]
        return dict(status="completed", elapsed=0.01, output=dict(trace=trace, score=2 if guidance else 1))


class PromptFixtureBenchmark(Benchmark):
    def grade(self, task, output, *, timeout):
        return dict(scores={"score": output["payload"]["score"]}, artifacts=[])


class EditFixturePrompt:
    @classmethod
    def normalize_config(cls, config, *, base_dir):
        return fields(config, {"active": False})

    def __init__(self, active):
        self.active = active

    def optimize(self, candidate, diagnosis, ctx):
        content = f"ACTIVE = {self.active}\ndef _task_execution_prompt():\n    return 'candidate'\n"
        candidate.write_bytes(PROMPT_BUILDER, content.encode())


@pytest.mark.usefixtures("direct_evaluation")
@pytest.mark.parametrize("active", [False, True])
def test_managed_prompt_guard_dispatches_one_probe_before_candidate_validation(recipe_config, tmp_path, active):
    prompt = tmp_path / "seed" / PROMPT_BUILDER
    prompt.parent.mkdir(parents=True)
    prompt.write_text("def _task_execution_prompt():\n    return 'parent'\n", encoding="utf-8")
    recipe_config["target"]["include"] = [PROMPT_BUILDER]
    recipe_config["scope"]["editable"] = [PROMPT_BUILDER]
    recipe_config["target"]["adapter"] = dict(module=__name__, name="PromptFixtureTarget")
    recipe_config["evaluation"]["benchmark"].update(module=__name__, name="PromptFixtureBenchmark")
    recipe_config["orchestrator"]["operators"].update(
        optimize=dict(module=__name__, name="EditFixturePrompt", config=dict(active=active)),
        filter=dict(module=JiuwenSourcePromptGuard.__module__, name="JiuwenSourcePromptGuard",
                    config=dict(prompt_source=dict(path=PROMPT_BUILDER, symbols=["_task_execution_prompt"]))),
    )
    with create_run(normalize_recipe(recipe_config, base_dir=tmp_path), run_dir=tmp_path / "run") as run:
        result = run.run()
    event = result["attempts"][0]["terminal"]["event"]
    assert event["status"] == ("promoted" if active else "rejected_filter"), event["reason"]
    evaluations = [item["evaluation_id"] for item in read_report(tmp_path / "run")["evaluations"]]
    assert sum(item.startswith("attempt-0:probe:") for item in evaluations) == 1
    assert ("attempt-0:candidate-val" in evaluations) is active
