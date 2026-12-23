# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Offline replay E2E test for fetched workspace_quickstart prepare and evaluate."""

from __future__ import annotations

import json

import pytest

from corsi.application.catalog.fetch import fetch_example
from corsi.cli import main as cli_main
from scripts.build_example_archives import build_all

pytestmark = pytest.mark.replay_e2e


def test_fetched_workspace_quickstart_prepares_and_evaluates_out_of_repo(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("CORSI_MODEL_API_KEY", "dummy-key-for-offline-eval")
    archive_dir = tmp_path / "releases"
    build_all(output_dir=archive_dir, version="0.1.0", selected=["workspace_quickstart"])
    workspace = tmp_path / "ws-demo"
    fetch_example(
        "workspace_quickstart",
        dest=workspace,
        version="0.1.0",
        source=str(archive_dir),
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
