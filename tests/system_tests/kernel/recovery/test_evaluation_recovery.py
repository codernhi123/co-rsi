# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Native HTTP recovery rules plus representative supervised end-to-end flows."""

import pytest

from corsi.kernel.assembly import create_run, resume_run
from corsi.kernel.recipe import load_recipe
from corsi.report.reporting import read_report
from tests.support.liteagent_http import provider
from tests.system_tests.substrate.evaluation.evaluation_recovery_recipe import environment, recipe

pytestmark = pytest.mark.replay_e2e


@pytest.mark.usefixtures("local_component_checks")
def test_frozen_budget_growth_filter_continue_and_replay(tmp_path, monkeypatch):
    path = recipe(tmp_path)
    count = 0

    def transform(response):
        nonlocal count
        count += 1
        if count in (1, 2):
            response["choices"][0].update(finish_reason="length")
        elif count == 4:
            response["choices"][0].update(finish_reason="content_filter")

    with provider(transform=transform) as (llm, requests):
        environment(monkeypatch, llm)
        with create_run(load_recipe(path), run_dir=tmp_path / "run") as run:
            result = run.evaluate_frozen()
            with pytest.raises(ValueError, match="cannot resume as evolution"):
                run.run()
        report = read_report(tmp_path / "run")
        assert result["reason"] == "evaluation_only" and len(requests) == 5
        assert [r["max_tokens"] for r in requests] == [16, 32, 64, 16, 16]
        assert not any(r.get("tools") for r in requests)
        assert not report["attempts"] and len(report["evaluations"]) == 1
        evaluation = report["evaluations"][0]
        assert evaluation["split"] == "test" and evaluation["complete"]
        assert evaluation["valid"] == 2 and evaluation["failure_scored"] == 1
        assert evaluation["denominator"] == 3 and evaluation["metrics"]["correct"] == pytest.approx(2 / 3)
        assert report["usage"]["known_calls"] == 5 and report["usage"]["known_tokens"] == 30
        assert report["usage"]["incomplete_usage"] == report["usage"]["unmetered"]
        assert report["usage"]["unmetered"] == 2
        assert evaluation["metrics"]["tokens"] == 8  # (3 requests + 0 failed score + 1 request) * 6 / 3
        before = {p.name: p.read_bytes() for p in (tmp_path / "run/usage").glob("*.json")}
        for key in ("OPENAI_API_KEY", "OPENAI_BASE_URL", "MODEL_NAME"):
            monkeypatch.delenv(key)
        assert read_report(tmp_path / "run")["evaluations"] == report["evaluations"]
        from corsi.application.doctor import PreflightError

        with pytest.raises(PreflightError, match="model.credentials"):
            with resume_run(tmp_path / "run"):
                pytest.fail("Resume bypassed required startup credentials")
        environment(monkeypatch, llm)
        with resume_run(tmp_path / "run") as run:
            assert run.evaluate_frozen() == result
        assert len(requests) == 5
        assert before == {p.name: p.read_bytes() for p in (tmp_path / "run/usage").glob("*.json")}
