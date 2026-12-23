# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Audit native Worker inputs and final Test isolation across promotion and rejection.

The local HTTP provider controls lifecycle behavior, not benchmark quality.
"""

import json
from collections import Counter

import pytest
import yaml

from corsi.kernel.assembly import create_run, resume_run
from corsi.kernel.recipe import load_recipe
from corsi.substrate.metering.llm_meter import UsageRecorder
from tests.support.liteagent_http import provider
from tests.unit_tests.harness.smoke_recipe import prepare

pytestmark = pytest.mark.replay_e2e


@pytest.mark.usefixtures("local_component_checks")
def test_promotion_and_rejection_keep_test_out_of_worker(tmp_path, monkeypatch):
    path = prepare(tmp_path / "prepared")
    config = yaml.safe_load(path.read_text())
    config["loop"]["max_attempts"] = 2
    validation = path.parent / "tasks/val.jsonl"
    # A single Validation task still detects both promotion and Gate leakage.
    (gate_task,) = [line for line in validation.read_text().splitlines() if json.loads(line)["task_id"] == "gate_json"]
    validation.write_text(gate_task + "\n")
    test = path.parent / "tasks/test.jsonl"
    test.write_text(
        json.dumps(
            dict(
                task_id="test-probe",
                group="independent-final-family",
                prompt="TEST_ONLY_PUBLIC: reply ok",
                expected="ok",
                grading="exact",
            )
        )
        + "\n"
    )
    config["evaluation"]["benchmark"]["config"]["test"] = "tasks/test.jsonl"
    path.write_text(yaml.safe_dump(config))
    agent = path.parent / "source/agent.yaml"
    settings = yaml.safe_load(agent.read_text())
    settings["skills"] = []
    agent.write_text(yaml.safe_dump(settings))
    requests, proposals = [], []

    def transform(response):
        request = requests[-1]
        messages = request["messages"]
        text = str(messages)
        can_edit = any(tool["function"]["name"] == "write_file" for tool in request.get("tools", []))
        choice = response["choices"][0]
        if can_edit and not any(message["role"] == "tool" for message in messages):
            version = len(proposals) + 1
            proposals.append(version)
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
                                arguments=json.dumps(
                                    dict(
                                        path="prompts/system.md",
                                        content=f"INTEGRATION_VERSION_{version}",
                                    )
                                ),
                            ),
                        )
                    ],
                ),
            )
        elif can_edit:
            choice["message"]["content"] = "done"
        elif "Analyze Train feedback" in text:
            choice["message"]["content"] = "Use a general strategy and retain correct behavior."
        elif "TEST_ONLY_PUBLIC" in text:
            choice["message"]["content"] = "ok"
        elif "INTEGRATION_VERSION_1" in text:
            answers = [
                ("18 + 24", "42"),
                ("1.25 times 2", "2.5"),
                ("person's name is Lin", '{"name":"Lin"}'),
            ]
            choice["message"]["content"] = next((answer for prompt, answer in answers if prompt in text), "wrong")
        else:
            choice["message"]["content"] = "wrong"

    with provider(transform=transform) as (llm, recorded):
        requests = recorded
        for key, value in (
            ("OPENAI_API_KEY", llm["api_key"]),
            ("OPENAI_BASE_URL", llm["base_url"]),
            ("MODEL_NAME", llm["model_name"]),
        ):
            monkeypatch.setenv(key, value)
        with create_run(load_recipe(path), run_dir=tmp_path / "run") as run:
            with pytest.raises(ValueError, match="final"):
                run.evaluate(run.root_id, "test", evaluation_id="too-early")
            result = run.run()
            events = [attempt["terminal"]["event"] for attempt in result["attempts"]]
            assert [event["status"] for event in events] == [
                "promoted",
                "rejected_gate",
            ]
            selected = events[0]["candidate"]["snapshot_id"]
            assert result["reason"] == "attempt_limit"
            assert result["selected_version"] == selected != run.root_id
            assert result["usage"]["incomplete_usage"] == result["usage"]["unmetered"]
            parent = run._kernel.snapshots.load(run.root_id)
            candidate = run._kernel.snapshots.load(selected)
            assert parent.files.keys() == candidate.files.keys()
            assert [path for path in parent.files if parent.files[path] != candidate.files[path]] == [
                "prompts/system.md"
            ]
            assert b"INTEGRATION_VERSION_1" in candidate.files["prompts/system.md"].content
            facts = UsageRecorder(run._kernel.archive).facts()
            assert {fact["context"]["purpose"] for fact in facts} == {
                "target_usage",
                "worker_usage",
                "grading_usage",
            }
            initial_usage = [fact for fact in facts if fact["context"]["attempt_id"] in (None, "attempt-0")]
            expected_unmetered = {
                "baseline": 1,
                "attempt-0:train": 2,
                "attempt-0:parent-val": 1,
                "attempt-0:candidate-val": 1,
            }
            assert (
                Counter(fact["context"]["evaluation_id"] for fact in initial_usage if fact["metering"] == "none")
                == expected_unmetered
            )
            assert (
                Counter(fact["context"]["evaluation_id"] for fact in initial_usage if not fact["usage"]["complete"])
                == expected_unmetered
            )
            workers = [fact for fact in facts if fact["context"]["purpose"] == "worker_usage"]
            assert {fact["context"]["stage"] for fact in workers} == {"diagnose", "optimize"}
            assert all(fact["granularity"] == "aggregate" for fact in workers)
            assert len({fact["call_id"] for fact in facts}) == len(facts)
            assert all(event["parent"]["snapshot_id"] == selected for event in events[1:])
            assert not any("TEST_ONLY_PUBLIC" in str(request["messages"]) for request in requests)
            audit = run.evaluate(selected, "test", evaluation_id="final-blind-1")
            assert audit["complete"] and audit["metrics"]["correct"] == 1
        worker_requests = []
        for request in requests:
            diagnosis = "Analyze Train feedback" in str(request["messages"])
            tools = request.get("tools", []) if not diagnosis else ()
            if diagnosis or any(tool["function"]["name"] == "write_file" for tool in tools):
                worker_requests.append(request)
        assert worker_requests and all(
            "TEST_ONLY_PUBLIC" not in str(request["messages"])
            and "person's name is Lin" not in str(request["messages"])
            for request in worker_requests
        )
        before = len(requests)
        with resume_run(tmp_path / "run") as run:
            assert run.run() == result
            assert run.evaluate(selected, "test", evaluation_id="final-blind-1") == audit
        assert len(requests) == before
    assert proposals == [1, 2]
