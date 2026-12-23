# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""An evaluation failure reaches Gate and retains the root for final audit."""

import json

import pytest
import yaml

from corsi.kernel.assembly import create_run
from corsi.kernel.recipe import load_recipe
from corsi.report.reporting import read_report
from tests.support.liteagent_http import provider
from tests.system_tests.substrate.evaluation.evaluation_recovery_recipe import environment, recipe

pytestmark = pytest.mark.replay_e2e


@pytest.mark.usefixtures("direct_evaluation")
def test_evolution_rejects_failed_gate_and_still_audits(tmp_path, monkeypatch):
    path = recipe(tmp_path, count=1)
    for split in ("train", "val"):
        tasks = path.parent / "tasks" / f"{split}.jsonl"
        first = tasks.read_text().splitlines()[0]
        tasks.write_text(first + "\n")
    config = yaml.safe_load(path.read_text())
    config["loop"]["max_attempts"] = 1
    path.write_text(yaml.safe_dump(config))
    candidate_prompt = "Use context and answer exactly."
    filtered = False
    requests = []

    def transform(response):
        nonlocal filtered
        request = requests[-1]
        messages = request["messages"]
        editing = any(t["function"]["name"] == "write_file" for t in request.get("tools", []))
        choice = response["choices"][0]
        if editing and not any(m["role"] == "tool" for m in messages):
            choice.update(
                finish_reason="tool_calls",
                message=dict(
                    role="assistant",
                    content=None,
                    tool_calls=[
                        dict(
                            id="edit",
                            type="function",
                            function=dict(
                                name="write_file",
                                arguments=json.dumps(dict(path="prompts/system.md", content=candidate_prompt)),
                            ),
                        )
                    ],
                ),
            )
        elif (
            not request.get("tools")
            and not filtered
            and any(candidate_prompt in (m.get("content") or "") for m in messages)
        ):
            filtered = True
            choice["finish_reason"] = "content_filter"

    with provider(transform=transform) as (llm, recorded):
        requests = recorded
        environment(monkeypatch, llm)
        with create_run(load_recipe(path), run_dir=tmp_path / "run") as run:
            result = run.run()
            assert result["reason"] == "attempt_limit"
            audit = run.audit(result["selected_version"])
        report = read_report(tmp_path / "run")
        assert filtered and audit["complete"]
        event = report["attempts"][0]["terminal"]["event"]
        assert event["status"] == "rejected_gate" and "failed tasks" in event["reason"]
        assert result["selected_version"] == report["root_id"]
        child = next(e for e in report["evaluations"] if e["evaluation_id"] == "attempt-0:candidate-val")
        assert child["complete"] and child["failure_scored"] == child["planned"] == 1
