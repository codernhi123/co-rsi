# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Real JiuwenSwarm SearchQA baseline retains the published scorer."""

import json
import os
import re
import shutil

import pytest
import yaml

from tests.support.benchmark_sources import searchqa_source as searchqa_source
from tests.system_tests.harness.jiuwenswarm.method_broker_scenario import PRIVATE, TARGET_MODEL, run_method_source

pytestmark = [
    pytest.mark.skipif(
    not os.environ.get("CORSI_JIUWEN_TASK_IMAGE"),
    reason="Select an explicit native Jiuwen Task image and mount Docker socket",
),
    pytest.mark.live_env,
]


def test_jiuwen_one_question_searchqa_baseline_uses_original_scorer(tmp_path, monkeypatch, searchqa_source):
    from corsi.adapters.benchmark.searchqa import data
    from corsi.application.experiment_run import execute
    from tests.support.liteagent_http import provider
    from tests.system_tests.harness.jiuwenswarm.jiuwenswarm_broker import jiuwenswarm_broker

    image = os.environ["CORSI_JIUWEN_TASK_IMAGE"]
    definition = data.definition()
    cache = tmp_path / "cache"
    shutil.copytree(searchqa_source, cache / definition["cache_key"])
    fixture = tmp_path / "fixtures"
    fixture.mkdir()
    (fixture / "sitecustomize.py").write_text(
        f"from corsi.adapters.benchmark.searchqa import data\ndata.definition = lambda: {definition!r}\n"
    )
    monkeypatch.syspath_prepend(str(fixture))
    from tests.unit_tests.run.experiment_configurations import configuration

    config = configuration(benchmark="searchqa", method="baseline", mode="baseline", harness="jiuwenswarm")
    config["evaluation"]["benchmark"]["config"]["counts"] = dict(train=1, val=1, test=1)
    config["target"]["runtime"].update(container_image=image, max_turns=1, max_calls=10, timeout=120)
    path = tmp_path / "baseline.yaml"
    path.write_text(yaml.safe_dump(config))

    def answer(response):
        match = re.search(r"test question (\d+)\?", str(model_calls[-1]["messages"]))
        assert match
        response["choices"][0]["message"]["content"] = "alias " + match[1]

    with provider(host="0.0.0.0", transform=answer) as (llm, model_calls):
        with jiuwenswarm_broker(tmp_path, monkeypatch, llm, image=image, timeout=120):
            monkeypatch.setenv("MODEL_NAME", llm["model_name"])
            result, code = execute(tmp_path / "run", config=path, offline=True, evaluate_only=True, dataset_cache=cache)
        assert len(model_calls) == 1
    assert code == 0 and result["final_complete"] and result["metrics"]["correct"] == 1


def test_searchqa_opro_uses_real_task_worker_prompt_selection_and_resume(tmp_path):
    source = run_method_source(tmp_path / "source", "searchqa", "opro")
    report, result = source.report, source.result
    assert result["final_complete"] and result["metrics"]["correct"] == 1
    assert report["selected_version"] != report["root_id"]
    (terminal,) = [attempt["terminal"]["event"] for attempt in report["attempts"]]
    assert terminal["status"] == "evaluated" and terminal["reason"]
    (test,) = [evaluation for evaluation in report["evaluations"] if evaluation["split"] == "test"]
    assert test["snapshot_id"] == report["selected_version"]
    assert all(evaluation["complete"] for evaluation in report["evaluations"])

    assert source.workers and all(not request.get("tools") for request in source.workers)
    worker_messages = [json.dumps(request["messages"]) for request in source.workers]
    assert all(canary not in messages for messages in worker_messages for canary in PRIVATE)
    assert any("TRAIN_QUESTION_" in messages for messages in worker_messages)
    initial_prompt = (source.root / "input/source/prompts/system.md").read_text().strip()
    selected_prompt = source.selected_prompt.decode().strip()
    assert source.marker in selected_prompt and initial_prompt != selected_prompt
    target_messages = [
        "\n".join(entry["content"] for entry in request["messages"] if isinstance(entry["content"], str))
        for request in source.calls
        if request["model"] == TARGET_MODEL
    ]
    assert any(initial_prompt in messages and source.marker not in messages for messages in target_messages)
    (sealed,) = [messages for messages in target_messages if "TEST_QUESTION_" in messages]
    assert selected_prompt in sealed

    outputs = []
    for path in (source.root / "run/evaluations").rglob("*.json"):
        fact = json.loads(path.read_bytes())
        if fact.get("kind") != "report":
            continue
        for item in fact["report"]["items"]:
            outputs += [
                call["result"]["output"]
                for call in item["calls"]
                if call["stage"] == "execute" and not call.get("error")
            ]
    assert outputs
    for output in outputs:
        trace = output["trace"]
        assert any(
            row.get("type") == "upstream_record"
            and row["record"].get("type") == "result"
            and row["record"]["status"] == "completed"
            for row in trace
        )
        task = next(row for row in trace if row.get("type") == "task_container")
        assert task["removed"] and task["model_only_network"] and task["mounts"] == 0
    # This test-only feedback grader is deliberately outside the production
    # deterministic whitelist. Keep its none facts/warnings; no model call may
    # add another incomplete record or unknown call count.
    assert result["usage"]["incomplete_usage"] == result["usage"]["unmetered"]
    assert result["usage"]["unknown_call_counts"] == result["usage"]["unmetered"]
    assert result["usage"]["known_calls"] == len(source.calls)
    changes = json.loads((source.root / "reports/evolution.json").read_bytes())["selected_changes"]
    assert changes == [dict(path="prompts/system.md", component="prompt", kind="modified")]
    assert (source.root / "changes.md").is_file()

    # Transfer requests use the same source through explicit image/environment arguments.
    reused = run_method_source(
        tmp_path / "unused",
        "searchqa",
        "opro",
        image=os.environ["CORSI_JIUWEN_TASK_IMAGE"],
        environment=os.environ.get("CORSI_JIUWEN_ENVIRONMENT", "/opt/corsi-backends/jiuwenswarm"),
    )
    assert reused.cached and reused.root == source.root
    assert not (tmp_path / "unused").exists()
