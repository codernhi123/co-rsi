# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Explicit final audit through the public CLI with a local model substitute."""

import io
import json
from contextlib import redirect_stderr, redirect_stdout

import pytest
import yaml

from corsi.cli import main
from corsi.kernel.assembly import create_run, resume_run
from corsi.kernel.recipe import load_recipe
from corsi.report.reporting import read_report
from tests.support.liteagent_http import provider
from tests.unit_tests.harness.smoke_recipe import prepare

pytestmark = pytest.mark.replay_e2e


@pytest.mark.usefixtures("local_component_checks")
def test_public_run_final_audit_is_explicit_cumulative_and_idempotent(tmp_path, monkeypatch):
    path = prepare(tmp_path / "prepared")
    config = yaml.safe_load(path.read_text())
    config["loop"]["max_attempts"] = 0
    (path.parent / "tasks/test.jsonl").write_text(
        json.dumps(
            dict(
                task_id="test-cli",
                group="test-cli-family",
                prompt="Final independent probe",
                expected="42",
            )
        )
        + "\n"
    )
    config["evaluation"]["benchmark"]["config"]["test"] = "tasks/test.jsonl"
    path.write_text(yaml.safe_dump(config))

    def command(*flags):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = main(["run", "--resume", "--output", str(tmp_path / "run"), "--format", "json", *flags])
        assert code == 0, stderr.getvalue()
        return json.loads(stdout.getvalue())

    with provider() as (llm, requests):
        for key, value in (
            ("OPENAI_API_KEY", llm["api_key"]),
            ("OPENAI_BASE_URL", llm["base_url"]),
            ("MODEL_NAME", llm["model_name"]),
        ):
            monkeypatch.setenv(key, value)
        with create_run(load_recipe(path), run_dir=tmp_path / "run"):
            pass
        original = command()
        assert "final_audit" not in original
        before = len(requests)
        result = command("--audit-final")
        assert result["final_audit"]["complete"]
        assert result["final_audit"]["metrics"]["correct"] == 1
        assert len(requests) > before
        assert result["usage"] == read_report(tmp_path / "run")["usage"]
        assert result["usage"]["known_tokens"] > original["usage"]["known_tokens"]
        count = len(requests)
        for key in ("OPENAI_API_KEY", "OPENAI_BASE_URL", "MODEL_NAME"):
            monkeypatch.delenv(key, raising=False)
        assert read_report(tmp_path / "run")["usage"] == result["usage"]
        from corsi.application.doctor import PreflightError

        with pytest.raises(PreflightError, match="model.credentials"):
            with resume_run(tmp_path / "run"):
                pytest.fail("Resume bypassed required startup credentials")
        for key, value in (
            ("OPENAI_API_KEY", llm["api_key"]),
            ("OPENAI_BASE_URL", llm["base_url"]),
            ("MODEL_NAME", llm["model_name"]),
        ):
            monkeypatch.setenv(key, value)
        assert command("--audit-final") == result
        assert len(requests) == count


@pytest.mark.usefixtures("local_component_checks")
def test_final_audit_does_not_run_when_evolution_budget_stops(tmp_path, monkeypatch):
    path = prepare(tmp_path / "prepared")
    config = yaml.safe_load(path.read_text())
    config["loop"]["budget"] = dict(token_limit=0)
    path.write_text(yaml.safe_dump(config))
    for key, value in dict(
        OPENAI_API_KEY="offline-fixture",
        OPENAI_BASE_URL="https://example.invalid/v1",
        MODEL_NAME="offline",
    ).items():
        monkeypatch.setenv(key, value)
    directory = tmp_path / "run"
    with create_run(load_recipe(path), run_dir=directory):
        pass
    initial = read_report(directory)
    assert initial["status"] == "prepared"
    assert not initial["attempts"] and not initial["evaluations"]
    stdout, stderr = io.StringIO(), io.StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        code = main(
            [
                "run",
                "--resume",
                "--output",
                str(directory),
                "--format",
                "json",
                "--audit-final",
            ]
        )
    assert code == 1, stderr.getvalue()
    result = json.loads(stdout.getvalue())
    assert result["final_audit"] == dict(status="not_started", reason="evolution_incomplete")
    assert result["usage"]["known_tokens"] == 0
