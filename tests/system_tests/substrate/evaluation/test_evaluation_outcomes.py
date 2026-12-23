# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Native HTTP recovery rules plus representative supervised end-to-end flows."""

import pytest
import yaml

from corsi.kernel.assembly import create_run
from corsi.kernel.recipe import load_recipe
from corsi.report.reporting import read_report
from tests.support.liteagent_http import provider
from tests.system_tests.substrate.evaluation.evaluation_recovery_recipe import environment, recipe

pytestmark = pytest.mark.replay_e2e


def test_transient_retry_keeps_unknown_usage_and_finishes(tmp_path, monkeypatch, direct_evaluation):
    path = recipe(tmp_path, count=2)
    with provider(failures=1) as (llm, requests):
        environment(monkeypatch, llm)
        with create_run(load_recipe(path), run_dir=tmp_path / "run") as run:
            assert run.evaluate_frozen()["reason"] == "evaluation_only"
        report = read_report(tmp_path / "run")
        assert [r["max_tokens"] for r in requests] == [16, 16, 16]
        assert requests[0]["messages"] == requests[1]["messages"]
        assert "Return 42 for item 0." in str(requests[0]["messages"])
        assert "Return 42 for item 1." in str(requests[2]["messages"])
        (evaluation,) = report["evaluations"]
        assert evaluation["complete"] and evaluation["valid"] == evaluation["planned"] == 2
        assert evaluation["metrics"]["correct"] == 1
        assert report["usage"]["known_calls"] == 3
        assert report["usage"]["incomplete_usage"] - report["usage"]["unmetered"] == 1
        assert report["usage"]["unmetered"] == 2


def test_exhausted_retry_continues_next_task(tmp_path, monkeypatch, direct_evaluation):
    path = recipe(tmp_path, retries=1, count=2)
    calls = 0

    def transform(response):
        nonlocal calls
        calls += 1
        if calls <= 2:
            response["choices"][0]["finish_reason"] = "length"

    with provider(transform=transform) as (llm, requests):
        environment(monkeypatch, llm)
        with create_run(load_recipe(path), run_dir=tmp_path / "run") as run:
            assert run.evaluate_frozen()["reason"] == "evaluation_only"
        report = read_report(tmp_path / "run")
        assert len(requests) == 3
        assert report["evaluations"][0]["metrics"]["correct"] == 0.5
        assert report["evaluations"][0]["failure_scored"] == 1


def test_authentication_failure_remains_fatal(tmp_path, monkeypatch, direct_evaluation):
    path = recipe(tmp_path, count=2)
    with provider(failures=20, failure_status=401) as (llm, requests):
        environment(monkeypatch, llm)
        with create_run(load_recipe(path), run_dir=tmp_path / "run") as run:
            with pytest.raises(RuntimeError, match="evaluation facility failed"):
                run.evaluate_frozen()
        assert len(requests) == 1
        report = read_report(tmp_path / "run")
        assert report["selected_version"] is None
        assert report["evaluations"][0]["not_started"] == 1


def test_run_budget_still_stops_without_fake_completed_score(tmp_path, monkeypatch, direct_evaluation):
    path = recipe(tmp_path, count=2)
    config = yaml.safe_load(path.read_text())
    config["loop"]["budget"] = {"token_limit": 0}
    path.write_text(yaml.safe_dump(config))
    with provider() as (llm, requests):
        environment(monkeypatch, llm)
        with create_run(load_recipe(path), run_dir=tmp_path / "run") as run:
            assert run.evaluate_frozen()["reason"] == "evaluation_incomplete"
        assert not requests
        report = read_report(tmp_path / "run")
        assert not report["evaluations"][0]["complete"]
        assert report["evaluations"][0]["coverage"] == 0


def test_http_content_filter_is_skipped_without_retry(tmp_path, monkeypatch, direct_evaluation):
    path = recipe(tmp_path, count=2)
    with provider(failures=1, failure_status=400, failure_code="content_filter") as (llm, requests):
        environment(monkeypatch, llm)
        with create_run(load_recipe(path), run_dir=tmp_path / "run") as run:
            assert run.evaluate_frozen()["reason"] == "evaluation_only"
        assert len(requests) == 2
        evaluation = read_report(tmp_path / "run")["evaluations"][0]
        assert evaluation["valid"] == 1 and evaluation["metrics"]["correct"] == 0.5
        assert evaluation["failures"][0]["cause"] == "filtered"
