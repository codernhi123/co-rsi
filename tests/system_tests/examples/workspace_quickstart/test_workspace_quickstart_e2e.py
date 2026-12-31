# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Offline replay E2E test for fetched workspace_quickstart prepare and evaluate."""

from __future__ import annotations

import json

import pytest

from corsi.application.catalog.fetch import fetch_example
from corsi.cli import main as cli_main
from tests.support.paths import PROJECT

pytestmark = pytest.mark.replay_e2e


def test_fetched_workspace_quickstart_prepares_and_evaluates_out_of_repo(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("CORSI_MODEL_API_KEY", "dummy-key-for-offline-eval")
    monkeypatch.setenv("CORSI_MODEL_BASE_URL", "http://127.0.0.1:1/v1")
    monkeypatch.setenv("CORSI_MODEL_NAME", "dummy-model-for-offline-eval")
    workspace = tmp_path / "ws-demo"
    fetch_example(
        "workspace_quickstart",
        dest=workspace,
        source=str(PROJECT),
    )

    eval_out = tmp_path / "eval-run"
    assert (
        cli_main(
            [
                "prepare",
                "--config",
                str(workspace / "recipe.yaml"),
                "--output",
                str(eval_out),
                "--format",
                "json",
            ]
        )
        == 0
    )
    prepared_run = json.loads(capsys.readouterr().out)
    assert prepared_run["status"] == "prepared"
    assert (
        cli_main(
            [
                "evaluate",
                "--output",
                str(eval_out),
                "--snapshot",
                prepared_run["root_id"],
                "--split",
                "train",
                "--evaluation-id",
                "baseline-train",
                "--format",
                "json",
            ]
        )
        == 0
    )
    eval_result = json.loads(capsys.readouterr().out)
    assert eval_result["complete"] is True
    assert eval_result["metrics"]["score"] < 1.0
    assert len(eval_result["items"]) == 4
