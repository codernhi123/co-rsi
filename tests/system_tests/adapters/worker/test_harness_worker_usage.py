# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Worker usage failure reaches the managed run before candidate creation."""

import pytest

from corsi.kernel.assembly import create_run
from corsi.kernel.recipe import load_recipe
from tests.support.liteagent_http import provider
from tests.unit_tests.harness.smoke_recipe import prepare

pytestmark = pytest.mark.replay_e2e


@pytest.mark.usefixtures("local_component_checks")
def test_worker_unknown_usage_never_creates_candidate(tmp_path, monkeypatch):
    path = prepare(tmp_path / "prepared")
    for split in ("train", "val"):
        tasks = path.parent / "tasks" / f"{split}.jsonl"
        tasks.write_text(tasks.read_text().splitlines()[0] + "\n")
    requests = []

    def transform(response):
        if "Analyze Train feedback" in str(requests[-1]["messages"]):
            response.pop("usage")

    with provider(transform=transform) as (llm, recorded):
        requests = recorded
        for key, value in (
            ("OPENAI_API_KEY", llm["api_key"]),
            ("OPENAI_BASE_URL", llm["base_url"]),
            ("MODEL_NAME", llm["model_name"]),
        ):
            monkeypatch.setenv(key, value)
        with create_run(load_recipe(path), run_dir=tmp_path / "run") as run:
            result = run.run()
            assert result["selected_version"] == run.root_id
            event = result["attempts"][0]["terminal"]["event"]
            assert event["status"] == "failed" and event["stage"] == "diagnose"
            assert "candidate" not in event
            assert result["usage"]["incomplete_usage"] - result["usage"]["unmetered"] == 1
            calls = len(requests)
            assert run.audit(run.root_id) == {"status": "not_started", "reason": "no_test_tasks"}
            assert len(requests) == calls
